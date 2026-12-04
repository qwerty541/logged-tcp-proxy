#!/usr/bin/env python3
"""Black-box integration test for the ``logged_tcp_proxy`` binary.

Unlike the in-crate tests in ``src/tests/`` (which call the relay functions
directly), this script exercises the *real compiled binary* end to end:

  * it starts a tiny echo server,
  * runs the proxy binary between a client and that echo server, and
  * checks that bytes the client sends are relayed to the echo server and back,
    AND that the proxy prints the payload to the console in the requested format
    (the whole point of the tool).

It also runs the deterministic recipes of the manual-testing peers
(``scripts/peer.py``) against the binary, so the commands they print keep working.

It uses only the Python standard library (sockets + subprocess + threads), so it
runs the same way on Linux, macOS and Windows.

Usage:

    python3 scripts/integration_test.py

By default it builds the debug binary with ``cargo build`` first. To test an
already-built binary (e.g. a release build) without rebuilding, point it at one:

    LOGGED_TCP_PROXY_BIN=target/release/logged_tcp_proxy python3 scripts/integration_test.py

Exits 0 if every case passes, non-zero otherwise.
"""

import contextlib
import http.server
import io
import os
import platform
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOST = "127.0.0.1"
START_TIMEOUT = 15.0  # seconds to wait for the proxy to start listening
IO_TIMEOUT = 5.0      # seconds for any single client socket operation


def fail(message, output=None):
    """Print the failure and exit non-zero.

    Pass the captured output as `output` whenever it is available (the proxy's,
    or each terminal's for a peer recipe): it is usually the only diagnostic
    material for a failure that reproduces on a CI runner and not locally. It
    is dumped before the message, which keeps the `FAIL:` line last and easy to
    spot, under a header repeating the message: the dump follows the previous
    case's OK line and must not be mistaken for that case's output."""
    if output is not None:
        print("---- captured output for %s ----\n%s----------------------" % (message, output))
    print("FAIL: " + message)
    sys.exit(1)


def binary_path():
    """Return the path to the proxy binary, building it if necessary."""
    override = os.environ.get("LOGGED_TCP_PROXY_BIN")
    if override:
        if not os.path.isfile(override):
            fail("LOGGED_TCP_PROXY_BIN points at a missing file: " + override)
        return override

    print("building binary with `cargo build` ...")
    subprocess.run(["cargo", "build"], cwd=ROOT, check=True)
    name = "logged_tcp_proxy" + (".exe" if platform.system() == "Windows" else "")
    path = os.path.join(ROOT, "target", "debug", name)
    if not os.path.isfile(path):
        fail("binary not found after build: " + path)
    return path


def _serve_echo(server):
    """Run the accept + echo loop for an already-bound, listening server socket."""

    def echo_conn(conn):
        with conn:
            while True:
                try:
                    data = conn.recv(4096)
                except OSError:
                    return
                if not data:
                    return
                conn.sendall(data)

    def serve():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return  # server socket closed -> stop
            threading.Thread(target=echo_conn, args=(conn,), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()


def start_echo_server():
    """Start an echo server on an ephemeral 127.0.0.1 port. Returns (socket, port)."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((HOST, 0))
    server.listen(8)
    port = server.getsockname()[1]
    _serve_echo(server)
    return server, port


def start_echo_server_on(host):
    """Start an echo server bound to whatever address family `host` resolves to (via
    getaddrinfo — the same name the proxy resolves), so the server is actually
    listening on an address the proxy will reach, even where `host` (e.g. `localhost`)
    resolves only to IPv6. Returns (socket, port)."""
    family, socktype, proto, _canon, sockaddr = socket.getaddrinfo(
        host, 0, type=socket.SOCK_STREAM
    )[0]
    server = socket.socket(family, socktype, proto)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(sockaddr)
    server.listen(8)
    port = server.getsockname()[1]
    _serve_echo(server)
    return server, port


def free_port():
    """Reserve an ephemeral port, then release it for the proxy to bind as its own
    --bind-listener-addr. Another process could take the port in between, a risk
    accepted here. Never use it for a destination that must stay down: that is what
    dead_port() is for."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind((HOST, 0))
    port = s.getsockname()[1]
    s.close()
    return port


@contextlib.contextmanager
def dead_port():
    """A 127.0.0.1 port nothing listens on, held while the block runs: the stand-in
    for a destination that is down.

    Not free_port(): a released port can be handed to the next bind, and the proxy's
    own would then refuse to start (its --remote-addr being its own address), while
    another program's would accept the connection. Not a socket that is only bound
    either: macOS silently drops a connection attempt to a port bound without
    listen(), so the proxy's connect would hang instead of being refused. So the
    port is the local end of a connection parked here, to a listener of its own that
    never accepts it: a connection attempt finds no listener there and is refused
    (by Windows only after about 2 s of retries, as for any closed port), and no
    other bind or connect is handed the port while it is held. On the way out the
    parked socket closes with a reset, which frees the port at once instead of
    leaving it in TIME_WAIT."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    parked = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind((HOST, 0))
        listener.listen(1)
        parked.bind((HOST, 0))  # explicitly, and without SO_REUSEADDR
        # l_onoff=1, l_linger=0: close() sends a reset. Windows' struct linger is two
        # u_shorts, everywhere else two ints (as in peer.py).
        parked.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                          struct.pack("HH" if os.name == "nt" else "ii", 1, 0))
        parked.connect(listener.getsockname())
        yield parked.getsockname()[1]
    finally:
        parked.close()
        listener.close()


def wait_for_listener(port):
    """Block until something is accepting connections on `port`."""
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((HOST, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.05)
    return False


def stop_proxy(proxy):
    """Terminate the proxy process and return its captured output."""
    proxy.terminate()
    try:
        output, _ = proxy.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        proxy.kill()
        output, _ = proxy.communicate()
    return output


def start_output_drain(proxy):
    """Continuously read the proxy's stdout into a list of lines from a background
    thread, so a test can poll the output while the proxy is still running. Once
    started, the thread owns the pipe: collect the final output with
    `drain_proxy_output()` instead of `stop_proxy()`. Returns (thread, lines)."""
    lines = []

    def _drain():
        for line in proxy.stdout:
            lines.append(line)

    thread = threading.Thread(target=_drain, daemon=True)
    thread.start()
    return thread, lines


def drain_proxy_output(proxy, thread, lines):
    """Terminate the proxy and return everything the drain thread captured."""
    proxy.terminate()
    try:
        proxy.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proxy.kill()
        proxy.wait()
    thread.join(timeout=5)
    return "".join(lines)


def wait_for_output(lines, pattern):
    """Poll the lines a drain thread captured (see `start_output_drain`), bounded
    by IO_TIMEOUT, until `pattern` matches the output so far. Returns the match,
    or None on timeout. Used for lines that trail what a client can observe on its
    own socket, such as a connection's close summary, which `drain_proxy_output`
    would otherwise cut short: its SIGTERM interrupts a connection still open (whose
    summary then reads `interrupted`), and on Windows `terminate()` kills the proxy
    before it writes anything more."""
    deadline = time.monotonic() + IO_TIMEOUT
    while True:
        found = re.search(pattern, "".join(lines))
        if found or time.monotonic() >= deadline:
            return found
        time.sleep(0.05)


def summary_pattern(port, reason, client_to_server, server_to_client, conn_id=r"\d+"):
    """A regex for the close summary of the client on local `port`, with exactly
    this reason and these byte counts, ending in its `<secs>.<millis>s` duration.
    Tagged with `conn_id` (any id by default), or untagged when it is None (the
    `--no-connection-ids` form). From 1 KiB up a count is followed by its readable
    size (`1143 B (1.1 KiB)`), which the in-crate tests pin; here it is optional."""
    tag = "" if conn_id is None else r"\[#%s\] " % conn_id
    readable = r"(?: \(\d+\.\d [KMGTPE]iB\))?"
    return (r"%sClosed connection from %s:%d \(%s\): client -> server %d B%s, "
            r"server -> client %d B%s in \d+\.\d{3}s"
            % (tag, re.escape(HOST), port, re.escape(reason), client_to_server, readable,
               server_to_client, readable))


def assert_tagged_connect_failure(output, case, client_port):
    """Assert the tagged connect-failure line was logged (presence, not a count:
    the listener-readiness probe produces its own tagged failure line too), and
    that the client on `client_port` got its close summary, with nothing relayed."""
    if not re.search(r"\[#\d+\] Failed to connect to destination", output):
        fail("[%s] the tagged connect-failure line was not logged" % case, output)
    if not re.search(summary_pattern(client_port, "connect to destination failed", 0, 0),
                     output):
        fail("[%s] the failed connection's close summary was not logged" % case, output)


def recv_exact(sock, count):
    """Read exactly `count` bytes from `sock`, or None on early EOF."""
    chunks = []
    remaining = count
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def start_proxy(binary, remote_port, level="debug", extra_args=(), env=None,
                popen_kwargs=None):
    """Spawn the proxy on a free port pointing at `remote_port`. Returns (proc, port).
    `env`, when given, replaces the environment the proxy inherits; `popen_kwargs`
    are passed on to subprocess.Popen (such as Windows' `creationflags`)."""
    proxy_port = free_port()
    proxy = subprocess.Popen(
        [
            binary,
            "--bind-listener-addr", "%s:%d" % (HOST, proxy_port),
            "--remote-addr", "%s:%d" % (HOST, remote_port),
            "--level", level,
        ]
        + list(extra_args),
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
        **(popen_kwargs or {}),
    )
    return proxy, proxy_port


def logged_tokens(output, separator, arrow="<"):
    """Every rendered byte of `output`'s `arrow` payload lines, in order. The
    proxy logs one line per read, so one payload can span several lines."""
    tokens = []
    marker = "] %s " % arrow
    for line in output.splitlines():
        at = line.find(marker)
        if at >= 0:
            tokens.extend(line[at + len(marker):].split(separator))
    return tokens


def run_case(binary, formatting, separator, render_byte):
    """Run one end-to-end case for a given `--formatting`/`--separator`.

    The payload is every byte value, so the binary itself pins how each of the
    256 bytes is rendered in this format (which is what makes the peers' copy of
    the renderings, checked against `RENDERINGS` in test_peer_recipes, mean
    something)."""
    echo_server, echo_port = start_echo_server()
    proxy_port = free_port()
    payload = bytes(range(256))

    proxy = subprocess.Popen(
        [
            binary,
            "--bind-listener-addr", "%s:%d" % (HOST, proxy_port),
            "--remote-addr", "%s:%d" % (HOST, echo_port),
            "--formatting", formatting,
            "--separator", separator,
            "--level", "debug",
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,  # env_logger writes to stderr; capture both
        text=True,
    )

    try:
        if not wait_for_listener(proxy_port):
            fail("[%s] proxy did not start listening within %ss" % (formatting, START_TIMEOUT))

        with socket.create_connection((HOST, proxy_port), timeout=IO_TIMEOUT) as client:
            client.settimeout(IO_TIMEOUT)
            client.sendall(payload)
            received = b""
            while len(received) < len(payload):
                chunk = client.recv(4096)
                if not chunk:
                    break
                received += chunk

        if received != payload:
            fail("[%s] echo mismatch: sent %r, got %r" % (formatting, payload, received))

        # Give the proxy a moment to flush its log lines before we stop it.
        time.sleep(0.3)
    finally:
        output = stop_proxy(proxy)
        echo_server.close()

    # Compared as rendered text, not as parsed numbers, so a lost zero-padding
    # ("8" for "08") fails. Joined across lines: the payload may span reads.
    expected = [render_byte(b) for b in payload]
    logged = logged_tokens(output, separator)
    if logged != expected:
        # Paired first, then the length boundary: with a duplicated payload
        # `logged` is the longer list, and indexing `expected` by its position
        # would raise instead of reporting the difference.
        differs = next((i for i, (got, want) in enumerate(zip(logged, expected)) if got != want),
                       min(len(logged), len(expected)))
        fail("[%s] the payload was logged as %d tokens, expected %d; first difference at "
             "byte %d: %r vs %r" % (formatting, len(logged), len(expected), differs,
                                    logged[differs:differs + 4], expected[differs:differs + 4]),
             output)

    print("OK [%s] relayed all %d byte values and logged each of them (%s ... %s)"
          % (formatting, len(payload), separator.join(expected[:3]), expected[-1]))


def start_asymmetric_server(reply):
    """Start a server that answers every connection with `reply`, whatever it was
    sent. Unlike the echo server the two directions carry DIFFERENT bytes, which is
    what makes it possible to tell which direction a logged line belongs to.
    Returns (socket, port)."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((HOST, 0))
    server.listen(8)
    port = server.getsockname()[1]

    def handle(conn):
        with conn:
            try:
                if conn.recv(4096):
                    conn.sendall(reply)
            except OSError:
                return

    def serve():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            threading.Thread(target=handle, args=(conn,), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    return server, port


def test_direction_markers_and_no_double_logging(binary):
    """Each direction is marked correctly and logged exactly once.

    `<` marks bytes read from the client, `>` marks bytes written back to it. Both
    directions are logged on the client stream; the server stream deliberately logs
    only its errors, so the same bytes are not printed a second time. An echo
    server cannot check any of this — with identical bytes both ways, swapped markers
    and doubled lines both look correct — so this case uses a remote whose reply
    differs from the request. Both payloads contain hex letters on purpose: a
    digit-only rendering (e.g. `11:22:33`) can collide with the RFC 3339 timestamp
    env_logger stamps on every line, which would break the exactly-once count."""
    request = bytes([0x1A, 0x2B, 0x3C])
    reply = bytes([0xAA, 0xBB, 0xCC])
    request_hex = ":".join("%02x" % b for b in request)
    reply_hex = ":".join("%02x" % b for b in reply)

    remote, remote_port = start_asymmetric_server(reply)
    proxy, proxy_port = start_proxy(binary, remote_port)
    try:
        if not wait_for_listener(proxy_port):
            fail("[markers] proxy did not start listening")
        with socket.create_connection((HOST, proxy_port), timeout=IO_TIMEOUT) as client:
            client.settimeout(IO_TIMEOUT)
            client.sendall(request)
            received = recv_exact(client, len(reply))
        if received != reply:
            fail("[markers] expected the remote's reply %r, got %r" % (reply, received))
        time.sleep(0.3)  # let the proxy flush its log lines
    finally:
        output = stop_proxy(proxy)
        remote.close()

    lines = output.splitlines()
    sent_out = [l for l in lines if ("< " + request_hex) in l]
    reply_in = [l for l in lines if ("> " + reply_hex) in l]

    # Direction: the client's bytes are `<`, the remote's reply is `>`.
    if len(sent_out) != 1 or len(reply_in) != 1:
        fail("[markers] expected exactly one `< %s` and one `> %s` line, got %d and %d"
             % (request_hex, reply_hex, len(sent_out), len(reply_in)), output)

    # Markers must not be swapped.
    if ("> " + request_hex) in output or ("< " + reply_hex) in output:
        fail("[markers] direction markers are swapped", output)

    # Both directions belong to one connection, so both payload lines must carry
    # the SAME `[#N]` id tag. The id is extracted rather than assumed: the
    # listener-readiness probe above is itself an accepted connection, so the data
    # connection's id is never simply #1.
    tagged_request = re.search(r"\[#(\d+)\] < " + re.escape(request_hex), output)
    if tagged_request is None:
        fail("[markers] the `<` payload line lacks its `[#N]` connection-id tag", output)
    conn_id = tagged_request.group(1)
    if ("[#%s] > %s" % (conn_id, reply_hex)) not in output:
        fail("[markers] the `>` reply line does not carry the same `[#%s]` tag" % conn_id, output)

    # De-duplication: neither payload may appear more than once anywhere in the
    # output, which is what the server stream's EventKindFilter guarantees.
    for label, payload_hex in (("request", request_hex), ("reply", reply_hex)):
        occurrences = output.count(payload_hex)
        if occurrences != 1:
            fail("[markers] the %s payload was logged %d times, expected exactly once"
                 % (label, occurrences), output)

    print("OK [markers] `<`/`>` mark the right direction and each payload is logged once")


def test_connection_id_tags(binary):
    """Concurrent connections get distinct `[#N]` ids, each bound to its own lines.

    Two clients are held open at the same time, so this covers exactly the
    interleaved output the ids exist to disentangle. Ids are extracted by regex and
    correlated through the tagged accept lines and each client's own local port —
    never assumed to be literal #1/#2, because the listener-readiness probe also
    consumes an id."""
    echo_server, echo_port = start_echo_server()
    proxy, proxy_port = start_proxy(binary, echo_port)
    # The drain thread owns the proxy's stdout from the start, so the test can
    # poll the output while the proxy is still running (see the summary wait
    # below) — a fixed post-close sleep would race the final terminate(), which
    # interrupts connections still open (on Windows it kills the proxy outright,
    # discarding lines the proxy has not yet written).
    drain, log_lines = start_output_drain(proxy)
    # Letter-bearing bytes, so the hex renderings can never collide with an
    # RFC 3339 timestamp (see test_direction_markers_and_no_double_logging). The
    # lengths differ, so each connection's close summary shows its own counts.
    payload_a = bytes([0x0A, 0x1B, 0x2C])
    payload_b = bytes([0xD3, 0xE4, 0xF5, 0xA6])
    hex_a = ":".join("%02x" % b for b in payload_a)
    hex_b = ":".join("%02x" % b for b in payload_b)

    def id_for(text, port, label):
        found = re.search(
            r"\[#(\d+)\] Incoming connection from %s:%d\b" % (re.escape(HOST), port),
            text,
        )
        if found is None:
            fail("[conn-ids] no tagged accept line for the %s client" % label, text)
        return found.group(1)

    try:
        if not wait_for_listener(proxy_port):
            fail("[conn-ids] proxy did not start listening")
        with socket.create_connection((HOST, proxy_port), timeout=IO_TIMEOUT) as client_a, \
                socket.create_connection((HOST, proxy_port), timeout=IO_TIMEOUT) as client_b:
            client_a.settimeout(IO_TIMEOUT)
            client_b.settimeout(IO_TIMEOUT)
            port_a = client_a.getsockname()[1]
            port_b = client_b.getsockname()[1]
            # Both clients are open before either payload is sent: the connections
            # genuinely overlap.
            client_a.sendall(payload_a)
            client_b.sendall(payload_b)
            if recv_exact(client_a, len(payload_a)) != payload_a:
                fail("[conn-ids] echo mismatch on the first client")
            if recv_exact(client_b, len(payload_b)) != payload_b:
                fail("[conn-ids] echo mismatch on the second client")
        # The accept lines were logged before the round trips completed, so the
        # ids are already extractable while the proxy still runs.
        id_a = id_for("".join(log_lines), port_a, "first")
        id_b = id_for("".join(log_lines), port_b, "second")
        # Wait (bounded) for both connections' close summaries — each connection's
        # last line, logged only once its handler has seen both sides finish —
        # before terminating the proxy.
        deadline = time.time() + IO_TIMEOUT
        while time.time() < deadline:
            text = "".join(log_lines)
            if all(("[#%s] Closed connection from " % i) in text for i in (id_a, id_b)):
                break
            time.sleep(0.05)
    finally:
        output = drain_proxy_output(proxy, drain, log_lines)
        echo_server.close()

    if id_a == id_b:
        fail("[conn-ids] both connections got the same id #%s" % id_a, output)

    # Each client's payload line carries its own connection's tag.
    for conn_id, payload_hex, label in ((id_a, hex_a, "first"), (id_b, hex_b, "second")):
        if ("[#%s] < %s" % (conn_id, payload_hex)) not in output:
            fail("[conn-ids] the %s client's payload line is not tagged [#%s]"
                 % (label, conn_id), output)

    # Exactly one closing line per direction, tagged with each connection's own id.
    # logged-stream's own shutdown and drop records (two identical pairs per
    # connection) stay silent. The server stream now logs only its `!` errors, and
    # the server-rst peer recipe pins that those carry the tag too.
    for conn_id, label in ((id_a, "first"), (id_b, "second")):
        for closed in ("- client -> server closed (client finished sending)",
                       "- server -> client closed (server finished sending)"):
            count = output.count("[#%s] %s" % (conn_id, closed))
            if count != 1:
                fail("[conn-ids] expected exactly one `[#%s] %s` line for the %s "
                     "connection, got %d" % (conn_id, closed, label, count), output)
    for silenced in ("Writer shutdown request.", "Deallocated."):
        if silenced in output:
            fail("[conn-ids] logged-stream's `%s` records must stay silent" % silenced,
                 output)

    # Exactly one close summary per connection, carrying that connection's own
    # counts (3 B each way for the first, 4 B for the second): the overlapping
    # connections do not share counters.
    for conn_id, port, length, label in ((id_a, port_a, len(payload_a), "first"),
                                         (id_b, port_b, len(payload_b), "second")):
        summaries = output.count("[#%s] Closed connection from " % conn_id)
        if summaries != 1:
            fail("[conn-ids] expected exactly 1 close summary for the %s connection "
                 "(#%s), got %d" % (label, conn_id, summaries), output)
        if not re.search(summary_pattern(port, "client finished sending first", length,
                                         length, conn_id), output):
            fail("[conn-ids] the %s connection's close summary does not count its own "
                 "%d B each way" % (label, length), output)

    print("OK [conn-ids] concurrent connections carry distinct ids #%s and #%s"
          % (id_a, id_b))


def test_no_connection_ids_flag(binary):
    """`--no-connection-ids` disables the tags entirely.

    The output returns to the untagged shape: no `[#` appears anywhere (the
    env_logger `[ts LEVEL]` framing never contains that sequence), while the
    payload and lifecycle lines — the close summary included — still print."""
    echo_server, echo_port = start_echo_server()
    proxy, proxy_port = start_proxy(binary, echo_port, extra_args=("--no-connection-ids",))
    drain, log_lines = start_output_drain(proxy)
    payload = bytes([0x5A, 0x6B, 0x7C])
    payload_hex = ":".join("%02x" % b for b in payload)
    try:
        if not wait_for_listener(proxy_port):
            fail("[no-conn-ids] proxy did not start listening")
        with socket.create_connection((HOST, proxy_port), timeout=IO_TIMEOUT) as client:
            client.settimeout(IO_TIMEOUT)
            client_port = client.getsockname()[1]
            client.sendall(payload)
            if recv_exact(client, len(payload)) != payload:
                fail("[no-conn-ids] echo mismatch")
        # The payload and accept lines are logged before the client can receive
        # its echo; only the close summary trails the close, so wait for it.
        untagged_summary = summary_pattern(client_port, "client finished sending first",
                                           len(payload), len(payload), conn_id=None)
        wait_for_output(log_lines, untagged_summary)
    finally:
        output = drain_proxy_output(proxy, drain, log_lines)
        echo_server.close()

    if payload_hex not in output:
        fail("[no-conn-ids] the payload must still be logged without connection ids", output)
    if "Incoming connection from" not in output:
        fail("[no-conn-ids] the accept line must still be logged without connection ids", output)
    if not re.search(untagged_summary, output):
        fail("[no-conn-ids] the close summary must still be logged without connection ids",
             output)
    if "[#" in output:
        fail("[no-conn-ids] output must carry no `[#N]` tags with --no-connection-ids", output)

    print("OK [no-conn-ids] --no-connection-ids removes the tags, output otherwise intact")


def test_no_close_summary_flag(binary):
    """`--no-close-summary` removes the close summary and nothing else.

    The absence is checked once the connection's last closing line — `- server ->
    client closed ...`, logged just before the summary would be, by the same task —
    is in the output, plus a grace period; the payload, accept and closing lines
    prove the relay really ran."""
    echo_server, echo_port = start_echo_server()
    proxy, proxy_port = start_proxy(binary, echo_port, extra_args=("--no-close-summary",))
    drain, log_lines = start_output_drain(proxy)
    payload = bytes([0x4B, 0x5C, 0x6D])
    payload_hex = ":".join("%02x" % b for b in payload)
    try:
        if not wait_for_listener(proxy_port):
            fail("[no-close-summary] proxy did not start listening")
        with socket.create_connection((HOST, proxy_port), timeout=IO_TIMEOUT) as client:
            client.settimeout(IO_TIMEOUT)
            client_port = client.getsockname()[1]
            client.sendall(payload)
            if recv_exact(client, len(payload)) != payload:
                fail("[no-close-summary] echo mismatch")
        accept = wait_for_output(log_lines, r"\[#(\d+)\] Incoming connection from %s:%d\b"
                                 % (re.escape(HOST), client_port))
        last_closed = None
        if accept is not None:
            # The echo server closes once it sees the client's close, so the
            # server -> client direction is the last to close.
            last_closed = ("[#%s] - server -> client closed (server finished sending)"
                           % accept.group(1))
            wait_for_output(log_lines, re.escape(last_closed))
            time.sleep(0.3)  # a summary would follow the closing lines at once
    finally:
        output = drain_proxy_output(proxy, drain, log_lines)
        echo_server.close()

    if payload_hex not in output:
        fail("[no-close-summary] the payload must still be logged", output)
    if not re.search(r"\[#\d+\] Incoming connection from %s:%d\b"
                     % (re.escape(HOST), client_port), output):
        fail("[no-close-summary] the accept line must still be logged", output)
    if last_closed is None or last_closed not in output:
        fail("[no-close-summary] the closing lines must still be logged", output)
    if "Closed connection from" in output:
        fail("[no-close-summary] no close summary may be logged with --no-close-summary",
             output)

    print("OK [no-close-summary] --no-close-summary removes the summary, output otherwise intact")


def test_level_filters_payload(binary):
    """`--level` controls whether the payload is printed at all.

    The payload is logged at `debug`, so it must appear at `--level debug` (the
    default) and `--level trace`, and be suppressed at `--level info` — while the
    `INFO` lifecycle lines still show, proving the relay really ran and the absence
    is not vacuous.

    Below `debug` the proxy does not even format the payload, which would be most of
    its work, so it must judge by the level that logging really enables rather than
    by `--level`: a `RUST_LOG` directive for logged-stream's module still prints the
    payload at `--level info`."""
    payload = bytes([0xDE, 0xAD, 0xBE, 0xEF])
    payload_hex = ":".join("%02x" % b for b in payload)

    def relay_at(level, rust_log=None):
        # `RUST_LOG` is set only where a run asks for it: one exported by whoever runs
        # this script (say `logged_stream=debug`) would change what a level prints.
        env = {name: value for name, value in os.environ.items() if name != "RUST_LOG"}
        if rust_log is not None:
            env["RUST_LOG"] = rust_log
        echo_server, echo_port = start_echo_server()
        proxy, proxy_port = start_proxy(binary, echo_port, level=level, env=env)
        drain, log_lines = start_output_drain(proxy)
        try:
            if not wait_for_listener(proxy_port):
                fail("[level] proxy did not start listening at --level %s" % level)
            with socket.create_connection((HOST, proxy_port), timeout=IO_TIMEOUT) as client:
                client.settimeout(IO_TIMEOUT)
                client_port = client.getsockname()[1]
                client.sendall(payload)
                received = recv_exact(client, len(payload))
            if received != payload:
                fail("[level] relay failed at --level %s: got %r" % (level, received))
            # The close summary is the connection's last line, at either level.
            summary = summary_pattern(client_port, "client finished sending first",
                                      len(payload), len(payload))
            wait_for_output(log_lines, summary)
        finally:
            output = drain_proxy_output(proxy, drain, log_lines)
            echo_server.close()
        return output, summary

    debug_output, _ = relay_at("debug")
    if payload_hex not in debug_output:
        fail("[level] the payload must be printed at --level debug", debug_output)

    info_output, info_summary = relay_at("info")
    if payload_hex in info_output:
        fail("[level] the payload must be hidden at --level info", info_output)
    # The relay still ran, so the lifecycle lines prove the absence above is real.
    if "Listener bound to" not in info_output:
        fail("[level] --level info should still print the INFO lifecycle lines", info_output)
    # The tagged accept line is INFO too: the id->peer mapping must survive
    # `--level info`, where the tagged payload lines are suppressed.
    if not re.search(r"\[#\d+\] Incoming connection from", info_output):
        fail("[level] the tagged accept line must remain visible at --level info", info_output)
    # So is the close summary: at `--level info` it is what says how, and how
    # much, a connection relayed.
    if not re.search(info_summary, info_output):
        fail("[level] the close summary must remain visible at --level info", info_output)

    trace_output, _ = relay_at("trace")
    if payload_hex not in trace_output:
        fail("[level] the payload must be printed at --level trace", trace_output)

    directive_output, _ = relay_at("info", rust_log="logged_stream=debug")
    if payload_hex not in directive_output:
        fail("[level] RUST_LOG=logged_stream=debug must print the payload at --level info",
             directive_output)

    print("OK [level] payload shown at debug and trace, hidden at info (lifecycle lines "
          "kept), shown at info with RUST_LOG=logged_stream=debug")


def test_unreachable_remote(binary):
    """With the remote down, the proxy must not panic: it logs the failure, closes
    the accepted client cleanly, and keeps serving."""
    # The proxy is stopped (in the inner finally) before the dead port is released.
    with dead_port() as remote_port:
        proxy_port = free_port()
        proxy = subprocess.Popen(
            [
                binary,
                "--bind-listener-addr", "%s:%d" % (HOST, proxy_port),
                "--remote-addr", "%s:%d" % (HOST, remote_port),
                "--level", "debug",
            ],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        drain, log_lines = start_output_drain(proxy)
        client_port = None
        try:
            if not wait_for_listener(proxy_port):
                fail("[unreachable-remote] proxy did not start listening")

            with socket.create_connection((HOST, proxy_port), timeout=IO_TIMEOUT) as client:
                client.settimeout(IO_TIMEOUT)
                client_port = client.getsockname()[1]
                try:
                    leftover = client.recv(16)  # expect a clean close (b"")
                except ConnectionResetError:
                    leftover = b""
                if leftover != b"":
                    fail("[unreachable-remote] proxy did not close the client, got %r"
                         % leftover)

            time.sleep(0.2)
            if proxy.poll() is not None:
                fail("[unreachable-remote] proxy exited after a failed remote connect (rc=%s)"
                     % proxy.returncode)
            wait_for_output(log_lines, summary_pattern(client_port,
                                                       "connect to destination failed", 0, 0))
        finally:
            output = drain_proxy_output(proxy, drain, log_lines)

    if "panic" in output.lower():
        fail("[unreachable-remote] proxy panicked instead of handling the error gracefully",
             output)
    assert_tagged_connect_failure(output, "unreachable-remote", client_port)
    print("OK [unreachable-remote] failure logged, client closed, proxy still serving")


def test_bind_failure(binary):
    """Binding to an address already in use must exit non-zero without panicking."""
    occupied = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    occupied.bind((HOST, 0))
    occupied.listen(1)
    in_use_port = occupied.getsockname()[1]
    remote_port = free_port()  # never dialed: the bind fails first
    try:
        completed = subprocess.run(
            [
                binary,
                "--bind-listener-addr", "%s:%d" % (HOST, in_use_port),
                "--remote-addr", "%s:%d" % (HOST, remote_port),
                "--level", "debug",
            ],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=15,
        )
    finally:
        occupied.close()

    if completed.returncode == 0:
        fail("[bind-failure] expected a non-zero exit when the bind address is in use")
    if "panic" in completed.stdout.lower():
        fail("[bind-failure] proxy panicked instead of exiting cleanly", completed.stdout)
    print("OK [bind-failure] exited non-zero (rc=%d) with a clean error" % completed.returncode)


def test_self_target(binary):
    """A remote that is the proxy's own listening address would loop every
    connection back into the proxy until --max-connections were in use, so the
    proxy must refuse to start, as a usage error (exit status 2), before it serves
    anything. Which addresses count is pinned in-crate (tests::cli_args); this case
    pins that the binary acts on it."""
    port = free_port()  # the proxy must exit before binding it
    try:
        completed = subprocess.run(
            [
                binary,
                "--bind-listener-addr", "%s:%d" % (HOST, port),
                "--remote-addr", "%s:%d" % (HOST, port),
            ],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=15,
        )
    except subprocess.TimeoutExpired:
        fail("[self-target] the proxy started instead of refusing -r equal to -b")
    if completed.returncode != 2 or "points at the proxy itself" not in completed.stdout:
        fail("[self-target] -r equal to -b must be refused as a usage error (exit 2), "
             "got rc=%d" % completed.returncode, completed.stdout)
    if "panic" in completed.stdout.lower():
        fail("[self-target] proxy panicked instead of refusing cleanly", completed.stdout)
    print("OK [self-target] -r equal to -b refused as a usage error (rc=2) before serving")


@contextlib.contextmanager
def signal_dispositions(disposition, signums):
    """Set `signums` to `disposition` (signal.SIG_IGN or signal.SIG_DFL) in this
    process while the block runs. A program started in the block inherits them across
    exec, as one started by `nohup` inherits SIGHUP ignored, and the proxy listens for
    SIGTERM and SIGHUP only when it does not start with them ignored. (Only the main
    thread may change dispositions; the cases run in it.)"""
    previous = [(signum, signal.signal(signum, disposition)) for signum in signums]
    try:
        yield
    finally:
        for signum, handler in previous:
            if handler is not None:  # None: not set from Python, nothing to restore
                signal.signal(signum, handler)


class CannotSignal(Exception):
    """This platform or runner cannot send the signal a case needs: the case is
    skipped, not failed."""


def send_ctrl_break(proxy):
    """Send Ctrl-Break to `proxy` (Windows). It is the one console event a test can
    send to a single process: the proxy must have been started in a process group of
    its own (CREATE_NEW_PROCESS_GROUP), and such a process never gets Ctrl-C at all.
    Sending the event needs a console to send it through, so on a runner without one
    this raises CannotSignal, which skips the case. It does so only while the proxy
    still runs: a proxy that already exited goes on to the case's exit status check."""
    try:
        proxy.send_signal(signal.CTRL_BREAK_EVENT)
    except OSError as error:
        if proxy.poll() is None:
            raise CannotSignal("Ctrl-Break cannot be sent here: %s" % error)


def check_clean_shutdown(binary, case, names, send, popen_kwargs=None, signums=()):
    """Stop the proxy with `send(proxy)` while one client is held open mid-
    conversation, and check that it shut down cleanly: exit status 0, one shutdown
    line, naming one of `names`, no forced exit, and after the shutdown line an
    `(interrupted)` close summary for the held client, with its counts.

    `signums` are the POSIX signals `send` sends: the proxy starts with them at their
    default disposition, so that a runner which ignores one (started under `nohup`,
    say) cannot pass it on to the proxy, which would then keep ignoring it. Once the
    process has exited its output is complete, so the check that every accepted
    connection (the listener-readiness probe included) has exactly one close summary
    is deterministic. `send` raises CannotSignal to skip the case."""
    echo_server, echo_port = start_echo_server()
    with signal_dispositions(signal.SIG_DFL, signums):
        proxy, proxy_port = start_proxy(binary, echo_port, level="info",
                                        popen_kwargs=popen_kwargs)
    name = " or ".join(names)
    payload = bytes([0xC0, 0xFF, 0xEE, 0x5A])
    output = ""
    held = None
    try:
        if not wait_for_listener(proxy_port):
            fail("[%s] proxy did not start listening" % case)
        held = socket.create_connection((HOST, proxy_port), timeout=IO_TIMEOUT)
        held.settimeout(IO_TIMEOUT)
        held_port = held.getsockname()[1]
        held.sendall(payload)
        if recv_exact(held, len(payload)) != payload:
            fail("[%s] echo mismatch on the held connection" % case)
        try:
            send(proxy)
        except CannotSignal as reason:
            print("SKIP [%s] %s" % (case, reason))
            return
        try:
            output = proxy.communicate(timeout=5)[0]
        except subprocess.TimeoutExpired:
            proxy.kill()
            fail("[%s] proxy did not exit within 5s of %s" % (case, name),
                 proxy.communicate()[0])
    finally:
        if held is not None:
            held.close()
        echo_server.close()
        if proxy.poll() is None:
            proxy.kill()
            proxy.communicate()

    if proxy.returncode != 0:
        fail("[%s] expected a clean exit (0) after %s, got rc=%s"
             % (case, name, proxy.returncode), output)

    if "second shutdown signal" in output:
        fail("[%s] %s forced an exit instead of one clean shutdown" % (case, name), output)
    summary = re.search(summary_pattern(held_port, "interrupted", len(payload), len(payload)),
                        output)
    if summary is None:
        fail("[%s] the held connection was not summarized as interrupted, with its "
             "%d B each way" % (case, len(payload)), output)
    shutdown_lines = list(re.finditer(
        r"Received shutdown signal \(([^)]+)\), stopping listener\.", output))
    if len(shutdown_lines) != 1 or shutdown_lines[0].group(1) not in names:
        fail("[%s] expected one shutdown line, naming %s, got %s"
             % (case, name, [line.group(0) for line in shutdown_lines]), output)
    if summary.start() < shutdown_lines[0].start():
        fail("[%s] the interrupted summary must follow the shutdown line" % case, output)
    accepted = sorted(re.findall(r"\[#(\d+)\] Incoming connection from ", output))
    closed = sorted(re.findall(r"\[#(\d+)\] Closed connection from ", output))
    if accepted != closed:
        fail("[%s] every accepted connection must have exactly one close summary "
             "(accepted %s, summarized %s)" % (case, accepted, closed), output)
    print("OK [%s] proxy shut down cleanly on %s (rc=0), summarizing open connections"
          % (case, name))


def test_shutdown_signals(binary):
    """Every shutdown signal stops the proxy cleanly (see check_clean_shutdown).

    On POSIX: SIGINT (Ctrl-C), SIGTERM (what `kill`, `docker stop` and `systemctl
    stop` send) and SIGHUP (the terminal was closed), each on its own. Then two
    signals sent back to back, which must still be one clean shutdown, not a forced
    exit: one request to stop can arrive as several signals. SIGTERM with SIGHUP is
    what systemd sends with `SendSIGHUP=yes` (a hang-up never forces an exit), and
    SIGINT with SIGTERM, two signals that can each force an exit, must be one request
    too, coming within half a second of each other. (The pair's shutdown line may
    name either signal.) Here a clean exit could also come before a wrongly forced
    one, so it is test_second_signal_forces_exit, whose shutdown cannot finish, that
    pins the half-second window.

    On Windows only Ctrl-Break (see send_ctrl_break). Closing the console window is
    tested by hand."""
    if platform.system() == "Windows":
        check_clean_shutdown(binary, "shutdown:Ctrl-Break", ("Ctrl-Break",),
                             send_ctrl_break,
                             {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP})
        return
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        check_clean_shutdown(binary, "shutdown:" + signum.name, (signum.name,),
                             lambda proxy, signum=signum: proxy.send_signal(signum),
                             signums=(signum,))
    for pair in ((signal.SIGTERM, signal.SIGHUP), (signal.SIGINT, signal.SIGTERM)):
        def send_both(proxy, pair=pair):
            for signum in pair:
                proxy.send_signal(signum)

        check_clean_shutdown(binary, "shutdown:" + "+".join(s.name for s in pair),
                             tuple(s.name for s in pair), send_both, signums=pair)


def test_ignored_signals_stay_ignored(binary):
    """A proxy started with SIGTERM and SIGHUP ignored keeps ignoring them, as it did
    before it handled them: `nohup` starts a program with SIGHUP ignored precisely
    so that closing the terminal does not stop it.

    The proxy still serves a new client after both signals, and SIGINT (which it
    always handles) then stops it cleanly. SIGINT must be the only shutdown signal it
    reports: had an ignored one reached it, that one would have been reported, or
    SIGINT would have counted as a second signal and forced a non-zero exit."""
    if platform.system() == "Windows":
        print("SKIP [ignored-signals] POSIX signals only")
        return

    echo_server, echo_port = start_echo_server()
    ignored = (signal.SIGTERM, signal.SIGHUP)
    with signal_dispositions(signal.SIG_IGN, ignored):
        proxy, proxy_port = start_proxy(binary, echo_port, level="info")
    payload = bytes([0x1F, 0x2E, 0x3D])

    def drive():
        """Send the ignored signals, relay, then SIGINT. Returns a problem, or None."""
        if not wait_for_listener(proxy_port):
            return "proxy did not start listening"
        for signum in ignored:
            proxy.send_signal(signum)
        try:
            with socket.create_connection((HOST, proxy_port), timeout=IO_TIMEOUT) as client:
                client.settimeout(IO_TIMEOUT)
                client.sendall(payload)
                received = recv_exact(client, len(payload))
        except OSError as error:  # a reset, say: the proxy was shutting down
            received = error
        if received != payload:
            return ("the proxy stopped relaying after the ignored SIGTERM and SIGHUP "
                    "(got %r)" % (received,))
        proxy.send_signal(signal.SIGINT)
        try:
            proxy.wait(timeout=5)
        except subprocess.TimeoutExpired:
            return "proxy did not exit within 5s of SIGINT"
        return None

    try:
        problem = drive()
    finally:
        echo_server.close()
        if proxy.poll() is None:
            proxy.kill()
        output = proxy.communicate()[0]

    if problem is not None:
        fail("[ignored-signals] " + problem, output)
    if proxy.returncode != 0:
        fail("[ignored-signals] expected a clean exit (0) after SIGINT, got rc=%s"
             % proxy.returncode, output)
    reported = re.findall(r"Received (?:a second )?shutdown signal \((\w+)\)", output)
    if reported != ["SIGINT"]:
        fail("[ignored-signals] SIGINT must be the only shutdown signal reported, got %s"
             % reported, output)
    print("OK [ignored-signals] SIGTERM and SIGHUP ignored at startup stay ignored; "
          "SIGINT still stops the proxy")


def test_second_signal_forces_exit(binary):
    """A second request to stop ends the proxy at once, however stuck the clean
    shutdown that the first one started is, with the status a shell shows for a
    program that the signal ended — while signals that never force an exit leave that
    shutdown running.

    Here the shutdown is stuck for good: the proxy's output pipe is never read, so
    once it is full, writing a log line blocks — first the relay's payload lines,
    then the shutdown line itself. (A full pipe is the deterministic stand-in for any
    shutdown that hangs, such as one waiting for a DNS lookup that never answers.)
    The proxy can then end only by a forced exit, so a signal that wrongly forced one
    cannot be hidden by a clean exit that came first.

    On POSIX the first request is SIGINT and SIGTERM sent back to back: the SIGTERM,
    within half a second of the first signal, is part of the same request. A SIGHUP a
    second later must not end the proxy either (a hang-up never forces an exit, as
    one hang-up can arrive as two signals), but a second SIGINT a second after that
    must, with status 130 (128 + 2).

    On Windows a second Ctrl-Break, a second after the first, must end it with
    STATUS_CONTROL_C_EXIT (see send_ctrl_break). Two events of one kind sent back to
    back may reach the proxy as one, as two SIGINTs may, and Ctrl-Break is the only
    event a test can send there: so the half-second window, the same code on every
    platform, is checked on POSIX only.

    Before the proxy handled a second signal, tokio swallowed it, and such a proxy
    could only be killed."""

    def sender(*signums):
        """A step that sends `signums` back to back."""
        def send(proxy):
            for signum in signums:
                proxy.send_signal(signum)
        return send

    # The steps the proxy must keep running after, each as (what is sent, how, why it
    # must keep running), then the second request to stop as (what is sent, how),
    # which must end the proxy with `status`.
    if platform.system() == "Windows":
        popen_kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        defaults = ()
        must_not_end = [
            ("Ctrl-Break", send_ctrl_break,
             "the shutdown cannot finish with the output pipe full"),
        ]
        must_end = ("a second Ctrl-Break", send_ctrl_break)
        status, status_text = 0xC000013A, "0xC000013A"
    else:
        popen_kwargs = None
        # SIGTERM and SIGHUP at their default disposition, so the proxy listens for
        # them: one it ignored (a runner started under `nohup` would pass SIGHUP on
        # ignored) could not force an exit either, and the checks that they do not
        # would pass vacuously. SIGINT it listens for anyway.
        defaults = (signal.SIGTERM, signal.SIGHUP)
        must_not_end = [
            ("SIGINT and SIGTERM sent back to back", sender(signal.SIGINT, signal.SIGTERM),
             "the shutdown cannot finish with the output pipe full, and the SIGTERM, "
             "within half a second of the SIGINT, is part of the same request"),
            ("SIGHUP", sender(signal.SIGHUP), "a hang-up never forces an exit"),
        ]
        must_end = ("a second SIGINT", sender(signal.SIGINT))
        status = 128 + signal.SIGINT
        status_text = str(status)

    echo_server, echo_port = start_echo_server()
    with signal_dispositions(signal.SIG_DFL, defaults):
        proxy, proxy_port = start_proxy(binary, echo_port, level="debug",
                                        popen_kwargs=popen_kwargs)
    # Deliberately no drain thread: the proxy's output pipe must fill up. Its output
    # is therefore read once, after the proxy has exited, in the cleanup below.
    stop = threading.Event()
    # Bytes the client has sent or got back, and when it last did either.
    moved = {"bytes": 0, "at": time.monotonic()}
    client = None

    def pump():
        chunk = bytes(range(256)) * 64
        try:
            while not stop.is_set():
                client.sendall(chunk)
                moved["bytes"] += len(chunk)
                moved["at"] = time.monotonic()
        except OSError:
            pass  # closed by the cleanup, or by the proxy's exit

    def sink():
        try:
            while not stop.is_set():
                data = client.recv(65536)
                if not data:
                    return
                moved["bytes"] += len(data)
                moved["at"] = time.monotonic()
        except OSError:
            pass

    def drive():
        """Stall the proxy, then take the steps. Returns (problem, seconds the proxy
        took to exit after the last); `problem` is None on success. Raises
        CannotSignal when a step cannot be sent here."""
        nonlocal client
        if not wait_for_listener(proxy_port):
            return "proxy did not start listening", None
        client = socket.create_connection((HOST, proxy_port), timeout=IO_TIMEOUT)
        threading.Thread(target=pump, daemon=True).start()
        threading.Thread(target=sink, daemon=True).start()
        # The relay stalls once a payload line no longer fits in the pipe, possibly
        # before anything is echoed: both directions are one task, which the first
        # blocked line stops. The client's sends then block too, once the socket
        # buffers are full. Wait (bounded) until it has moved some bytes, and then
        # none for a second.
        deadline = time.monotonic() + START_TIMEOUT
        while moved["bytes"] == 0 or time.monotonic() - moved["at"] < 1.0:
            if time.monotonic() > deadline:
                return ("the relay never stalled on the full output pipe (%d B moved)"
                        % moved["bytes"]), None
            time.sleep(0.05)
        for sent, send, why in must_not_end:
            send(proxy)
            try:
                proxy.wait(timeout=1)
                return ("the proxy exited (rc=%s) within a second of %s, but %s"
                        % (proxy.returncode, sent, why)), None
            except subprocess.TimeoutExpired:
                pass  # still shutting down, as it must be
        sent, send = must_end
        sent_at = time.monotonic()
        send(proxy)
        try:
            proxy.wait(timeout=5)
        except subprocess.TimeoutExpired:
            return "the proxy was still running 5s after %s" % sent, None
        return None, time.monotonic() - sent_at

    skipped = None
    try:
        problem, took = drive()
    except CannotSignal as reason:
        skipped = reason
    finally:
        stop.set()
        if client is not None:
            try:
                client.shutdown(socket.SHUT_RDWR)  # wakes the pump and the sink
            except OSError:
                pass
            client.close()
        echo_server.close()
        if proxy.poll() is None:
            proxy.kill()
        output = proxy.communicate()[0]

    if skipped is not None:
        print("SKIP [second-signal] %s" % skipped)
        return
    # The output is mostly payload lines: its end is what explains a failure.
    tail = "\n".join(output.splitlines()[-15:]) + "\n"
    if problem is not None:
        fail("[second-signal] " + problem, tail)
    if proxy.returncode != status:
        fail("[second-signal] expected exit status %s after %s, got rc=%s"
             % (status_text, must_end[0], proxy.returncode), tail)
    print("OK [second-signal] a stuck shutdown kept running after %s; %s ended it at "
          "once (rc=%s, %.1fs)"
          % (", then ".join(step[0] for step in must_not_end), must_end[0], status_text,
             took))


def test_http(binary):
    """A real HTTP request/response (stdlib http.server + urllib) is relayed."""
    body = b"Hello through the proxy"

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 (name mandated by BaseHTTPRequestHandler)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass  # keep test output quiet

    httpd = http.server.HTTPServer((HOST, 0), Handler)
    http_port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    proxy, proxy_port = start_proxy(binary, http_port)
    try:
        if not wait_for_listener(proxy_port):
            fail("[http] proxy did not start listening")
        url = "http://%s:%d/" % (HOST, proxy_port)
        # Talk to the proxy directly, ignoring any HTTP_PROXY in the environment.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=IO_TIMEOUT) as response:
            status = response.status
            received = response.read()
        if status != 200:
            fail("[http] expected status 200, got %s" % status)
        if received != body:
            fail("[http] response body mismatch: %r" % received)
    finally:
        httpd.shutdown()
        output = stop_proxy(proxy)

    if "panic" in output.lower():
        fail("[http] proxy panicked while relaying HTTP", output)
    print("OK [http] real HTTP request relayed through the proxy")


def start_modbus_server(registers):
    """Start a minimal real Modbus TCP server serving `registers`. Returns (sock, port)."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((HOST, 0))
    server.listen(8)
    port = server.getsockname()[1]

    def handle(conn):
        with conn:
            while True:
                header = recv_exact(conn, 7)  # MBAP header
                if header is None:
                    return
                transaction_id, _protocol, length, unit = struct.unpack(">HHHB", header)
                pdu = recv_exact(conn, length - 1)  # length counts the unit id + PDU
                if pdu is None:
                    return
                function = pdu[0]
                if function == 0x03:  # read holding registers
                    start, qty = struct.unpack(">HH", pdu[1:5])
                    data = b"".join(struct.pack(">H", registers[start + i]) for i in range(qty))
                    response_pdu = struct.pack(">BB", 0x03, len(data)) + data
                else:  # illegal-function exception
                    response_pdu = struct.pack(">BB", function | 0x80, 0x01)
                frame = struct.pack(">HHHB", transaction_id, 0, len(response_pdu) + 1, unit)
                conn.sendall(frame + response_pdu)

    def serve():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            threading.Thread(target=handle, args=(conn,), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    return server, port


def test_modbus(binary):
    """A real Modbus TCP read-holding-registers exchange is relayed and logged."""
    registers = [0x1111, 0x2222, 0x3333, 0x4444]
    modbus_server, modbus_port = start_modbus_server(registers)
    proxy, proxy_port = start_proxy(binary, modbus_port)

    transaction_id = 0x0001
    request_pdu = struct.pack(">BHH", 0x03, 0x0000, len(registers))  # fc, start addr, count
    request = struct.pack(">HHHB", transaction_id, 0, len(request_pdu) + 1, 0x01) + request_pdu

    try:
        if not wait_for_listener(proxy_port):
            fail("[modbus] proxy did not start listening")
        with socket.create_connection((HOST, proxy_port), timeout=IO_TIMEOUT) as client:
            client.settimeout(IO_TIMEOUT)
            client.sendall(request)
            header = recv_exact(client, 7)
            if header is None:
                fail("[modbus] no response header relayed by the proxy")
            response_tid, _protocol, length, _unit = struct.unpack(">HHHB", header)
            response_pdu = recv_exact(client, length - 1)
            if response_pdu is None:
                fail("[modbus] truncated response relayed by the proxy")
    finally:
        modbus_server.close()
        output = stop_proxy(proxy)

    if response_tid != transaction_id:
        fail("[modbus] transaction id mismatch: %d != %d" % (response_tid, transaction_id))
    if response_pdu[0] != 0x03 or response_pdu[1] != len(registers) * 2:
        fail("[modbus] unexpected response PDU: %r" % response_pdu)
    values = list(struct.unpack(">" + "H" * len(registers), response_pdu[2:2 + response_pdu[1]]))
    if values != registers:
        fail("[modbus] register values mismatch: %r != %r" % (values, registers))

    # The proxy should have logged the raw request frame in hex (its whole purpose).
    request_hex = ":".join("%02x" % b for b in request)
    if request_hex not in output:
        fail("[modbus] proxy did not log the MODBUS request frame %s" % request_hex, output)
    print("OK [modbus] real MODBUS read-holding-registers relayed and logged")


def test_threads(binary):
    """The runtime honors `--threads`: a custom count still relays bytes, and an
    invalid count (0, which Tokio forbids) is rejected at startup."""
    # A valid custom thread count must produce a working runtime that relays.
    echo_server, echo_port = start_echo_server()
    proxy_port = free_port()
    payload = bytes([0xDE, 0xAD, 0xBE, 0xEF])
    proxy = subprocess.Popen(
        [
            binary,
            "--bind-listener-addr", "%s:%d" % (HOST, proxy_port),
            "--remote-addr", "%s:%d" % (HOST, echo_port),
            "--threads", "8",
            "--level", "info",
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        if not wait_for_listener(proxy_port):
            fail("[threads] proxy did not start listening with --threads 8")
        with socket.create_connection((HOST, proxy_port), timeout=IO_TIMEOUT) as client:
            client.settimeout(IO_TIMEOUT)
            client.sendall(payload)
            received = recv_exact(client, len(payload))
        if received != payload:
            fail("[threads] echo mismatch: sent %r, got %r" % (payload, received))
    finally:
        output = stop_proxy(proxy)
        echo_server.close()
    if "panic" in output.lower():
        fail("[threads] proxy panicked with a custom thread count", output)

    # An out-of-range count (0) must be rejected by clap with a non-zero exit.
    completed = subprocess.run(
        [
            binary,
            "--bind-listener-addr", "%s:%d" % (HOST, free_port()),
            "--remote-addr", "%s:%d" % (HOST, free_port()),
            "--threads", "0",
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=15,
    )
    if completed.returncode == 0:
        fail("[threads] expected a non-zero exit for --threads 0")
    if "panic" in completed.stdout.lower():
        fail("[threads] proxy panicked instead of rejecting --threads 0", completed.stdout)
    print("OK [threads] custom thread count relays and 0 is rejected")


def test_hostname_remote(binary):
    """A `hostname:port` remote (not just IP:port) is resolved via DNS and relayed.
    The echo server binds on whatever address family `localhost` resolves to (the same
    name the proxy resolves), so it is reachable even on hosts where `localhost` is
    IPv6-only; the proxy also tries every resolved address, so v4/v6 ordering never
    matters."""
    echo_server, echo_port = start_echo_server_on("localhost")
    proxy_port = free_port()
    payload = bytes([0x00, 0x11, 0x22, 0x33, 0x44])
    proxy = subprocess.Popen(
        [
            binary,
            "--bind-listener-addr", "%s:%d" % (HOST, proxy_port),
            "--remote-addr", "localhost:%d" % echo_port,
            "--level", "debug",
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        if not wait_for_listener(proxy_port):
            fail("[hostname] proxy did not start listening with a hostname remote")
        with socket.create_connection((HOST, proxy_port), timeout=IO_TIMEOUT) as client:
            client.settimeout(IO_TIMEOUT)
            client.sendall(payload)
            received = recv_exact(client, len(payload))
        if received != payload:
            fail("[hostname] echo mismatch through a hostname remote: sent %r, got %r"
                 % (payload, received))
        time.sleep(0.3)
    finally:
        output = stop_proxy(proxy)
        echo_server.close()

    if "panic" in output.lower():
        fail("[hostname] proxy panicked relaying through a hostname remote", output)
    # The payload must still be logged (lowerhex default), proving the relay ran.
    expected = ":".join("%02x" % b for b in payload)
    if expected not in output:
        fail("[hostname] payload not logged through a hostname remote", output)
    # And the resolved-peer INFO line names the hostname target it reached, tagged
    # with the connection's id.
    if not re.search(r"\[#\d+\] Connected to destination localhost:%d\b" % echo_port, output):
        fail("[hostname] proxy did not log the tagged resolved destination for a hostname remote",
             output)
    print("OK [hostname] relayed through localhost:%d (DNS-resolved) and logged it" % echo_port)


def test_unresolvable_remote(binary):
    """A hostname that never resolves is handled like an unreachable remote: the
    proxy logs the failure, closes the client cleanly, keeps serving, and does not
    panic. `.invalid` is reserved (RFC 6761) and never resolves on any platform, so
    this needs no network."""
    proxy_port = free_port()
    proxy = subprocess.Popen(
        [
            binary,
            "--bind-listener-addr", "%s:%d" % (HOST, proxy_port),
            "--remote-addr", "nonexistent.invalid:65000",
            "--level", "debug",
        ],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    drain, log_lines = start_output_drain(proxy)
    client_port = None
    try:
        if not wait_for_listener(proxy_port):
            fail("[unresolvable-remote] proxy did not start listening")

        with socket.create_connection((HOST, proxy_port), timeout=IO_TIMEOUT) as client:
            client.settimeout(IO_TIMEOUT)
            client_port = client.getsockname()[1]
            try:
                leftover = client.recv(16)  # expect a clean close (b"")
            except ConnectionResetError:
                leftover = b""
            if leftover != b"":
                fail("[unresolvable-remote] proxy did not close the client, got %r" % leftover)

        time.sleep(0.2)
        if proxy.poll() is not None:
            fail("[unresolvable-remote] proxy exited after a failed resolution (rc=%s)"
                 % proxy.returncode)
        wait_for_output(log_lines, summary_pattern(client_port, "connect to destination failed",
                                                   0, 0))
    finally:
        output = drain_proxy_output(proxy, drain, log_lines)

    if "panic" in output.lower():
        fail("[unresolvable-remote] proxy panicked instead of handling the DNS failure", output)
    assert_tagged_connect_failure(output, "unresolvable-remote", client_port)
    print("OK [unresolvable-remote] DNS failure logged, client closed, proxy still serving")


PEER = os.path.join(ROOT, "scripts", "peer.py")
# How the proxy renders one byte for each `--formatting` value. The cases in
# main() check these against the real binary; the peers must render the same.
RENDERINGS = {
    "lowerhex": lambda b: "%02x" % b,
    "upperhex": lambda b: "%02X" % b,
    "decimal": lambda b: "%d" % b,
    "octal": lambda b: "%03o" % b,
    "binary": lambda b: format(b, "08b"),
}


def load_peer():
    """Import scripts/peer.py for its recipe table. The script's directory is
    put on sys.path explicitly (so this also works under `python -I`), and
    bytecode writing is turned off so the import leaves no __pycache__ behind."""
    sys.dont_write_bytecode = True
    scripts = os.path.dirname(os.path.abspath(__file__))
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import peer
    return peer


def missing_in_order(text, needles):
    """None when `needles` all occur in `text` in this order. Otherwise what is
    missing, worded to follow "did not print": the first needle that does not
    occur after the previous one, plus "(only before it)" when it occurs between
    the needle before that and the previous one, as when two lines come out
    swapped. (Anywhere earlier is not enough: a needle can recur, or be part of
    an earlier needle's line, without anything being out of order.)"""
    position = 0
    previous = None  # (needle, where its search began, where it was found)
    for needle in needles:
        found = text.find(needle, position)
        if found < 0:
            if previous is None:
                return repr(needle)
            previous_needle, previous_start, previous_found = previous
            swapped = 0 <= text.find(needle, previous_start) < previous_found
            return "%r after %r%s" % (needle, previous_needle,
                                      " (only before it)" if swapped else "")
        previous = (needle, position, found)
        position = found + len(needle)
    return None


def run_peer_recipe(binary, peer, recipe):
    """Run one `ci` recipe of scripts/peer.py for real: the peer server, the
    proxy and the peer client on ephemeral ports, started in that order. The
    server and the proxy are each awaited through their own ready line, never a
    probe connection, so the client is the proxy's `[#1]`; the client then runs
    to completion."""
    case = "peer:" + recipe["name"]
    processes = {}
    drains = {}

    def spawn(role, argv, stdin=None):
        processes[role] = subprocess.Popen(
            argv,
            cwd=ROOT,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,  # the proxy logs to stderr
            text=True,
        )
        drains[role] = start_output_drain(processes[role])
        if stdin is not None:
            processes[role].stdin.write(stdin)
            processes[role].stdin.close()

    def output(role):
        return "".join(drains[role][1]) if role in drains else ""

    def all_output():
        return "".join("---- %s ----\n%s" % (role, output(role)) for role in processes)

    proxy_rc = None  # set below, before the cleanup terminates the proxy

    def wait_for(role, pattern):
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            match = re.search(pattern, output(role))
            if match:
                return match
            time.sleep(0.05)
        fail("[%s] the %s never printed %r" % (case, role, pattern), all_output())

    try:
        spawn("server", [sys.executable, PEER, "server", "-L", HOST + ":0", "--once"]
              + recipe["server"])
        server_port = int(wait_for("server", r"listening on 127\.0\.0\.1:(\d+)").group(1))
        spawn("proxy", [binary, "-b", HOST + ":0", "-r", "%s:%d" % (HOST, server_port)]
              + peer.PROXY_BASE + recipe["proxy"])
        proxy_port = int(wait_for("proxy", r"Listener bound to 127\.0\.0\.1:(\d+)").group(1))
        spawn("client", [sys.executable, PEER, "client", "-C", "%s:%d" % (HOST, proxy_port)]
              + recipe["client"], stdin=recipe.get("stdin"))
        for role in ("client", "server"):  # both end on their own
            try:
                processes[role].wait(timeout=START_TIMEOUT)
            except subprocess.TimeoutExpired:
                fail("[%s] the %s did not finish" % (case, role), all_output())
        # The proxy's last lines (its closing lines and the close summary) trail the
        # peers slightly: wait (bounded) for its expected lines rather than sleeping
        # a fixed time.
        deadline = time.monotonic() + IO_TIMEOUT
        while time.monotonic() < deadline:
            if missing_in_order(output("proxy"), recipe["expect"]["proxy"]) is None:
                break
            time.sleep(0.05)
        # Before the cleanup terminates it: a proxy that exited on its own (a
        # panic, say) after printing the expected lines must not pass.
        proxy_rc = processes["proxy"].poll()
    finally:
        for process in processes.values():
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        for thread, _ in drains.values():
            thread.join(timeout=5)

    if proxy_rc is not None:
        fail("[%s] the proxy exited on its own (rc=%s) instead of serving until the end"
             % (case, proxy_rc), all_output())
    for role in ("client", "server"):
        if processes[role].returncode != 0 or "Traceback" in output(role):
            fail("[%s] the %s exited with rc=%s" % (case, role, processes[role].returncode),
                 all_output())
    for role in ("client", "proxy", "server"):
        missing = missing_in_order(output(role), recipe["expect"][role])
        if missing is not None:
            fail("[%s] the %s did not print %s" % (case, role, missing), all_output())
        for unwanted in recipe.get("absent", {}).get(role, []):
            if unwanted in output(role):
                fail("[%s] the %s printed %r" % (case, role, unwanted), all_output())

    # The client connected exactly once, and that connection is the proxy's #1.
    client_port = re.search(r"\[c:(\d+)\] \* connected", output("client")).group(1)
    if "[#1] Incoming connection from %s:%s\n" % (HOST, client_port) not in output("proxy"):
        fail("[%s] the client (port %s) is not the proxy's [#1]" % (case, client_port),
             all_output())
    if "[#2]" in output("proxy"):
        fail("[%s] the proxy saw a second connection" % case, all_output())
    # The connection ends with its close summary: no line of it may follow. (The
    # ordered `expect` needles alone would let a stray line after it pass.)
    tagged = [line for line in output("proxy").splitlines() if "[#1] " in line]
    if not tagged or "[#1] Closed connection from %s:%s " % (HOST, client_port) not in tagged[-1]:
        fail("[%s] the proxy's last [#1] line is not the connection's close summary" % case,
             all_output())

    print("OK [%s] %s" % (case, recipe["about"]))


def check_fin_logged_before_shutdown(peer):
    """Conn.shut() prints its "- FIN sent" line before it shuts the socket down,
    as Conn.send() prints a payload before sending it. The other side can answer
    a FIN at once, and the reader thread prints that answer (its "= EOF"), so a
    line logged after the shutdown could come out below the answer, against the
    order the recipes expect. A real run catches that only rarely (it once failed
    the pipe recipe on a Windows runner), so the order of the two calls is
    checked directly, on a socket pair."""
    calls = []

    class RecordingSocket:
        """A real socket, except that shutdown() is recorded."""

        def __init__(self, sock):
            self.sock = sock

        def shutdown(self, how):
            calls.append("shutdown")
            self.sock.shutdown(how)

        def __getattr__(self, name):  # everything else: fileno() for select(), recv()
            return getattr(self.sock, name)

    class RecordingLog:
        """Records the lines a peer.Log would print."""

        def event(self, tag, kind, text):
            calls.append(kind + " " + text)

        def data(self, tag, arrow, data):
            calls.append(arrow)

    ours, theirs = socket.socketpair()
    conn = peer.Conn(RecordingSocket(ours), RecordingLog(), "c:0", "client")
    try:
        conn.shut()
    finally:
        conn.stop.set()  # as finish() does: the reader polls, so it stops promptly
        conn.reader.join()
        ours.close()
        theirs.close()
    if len(calls) != 2 or not calls[0].startswith("- FIN sent") or calls[1] != "shutdown":
        fail("[peer] Conn.shut() must log '- FIN sent' before it shuts the socket down, "
             "not after; got %r" % calls)


def test_peer_recipes(binary):
    """The manual-testing peers (scripts/peer.py) keep working against the real
    binary: their byte renderings match RENDERINGS (which the relay + logging
    cases check against the binary) for all 256 byte values, a loop must still
    be paced, "- FIN sent" is printed before the FIN goes out (see
    check_fin_logged_before_shutdown), every recipe still parses and prints, and
    every recipe marked `ci` runs for real (see run_peer_recipe)."""
    peer = load_peer()
    if set(peer.FORMATS) != set(RENDERINGS):
        fail("[peer] peer.py's -f values %s differ from the proxy's %s"
             % (sorted(peer.FORMATS), sorted(RENDERINGS)))
    for formatting, render in RENDERINGS.items():
        for byte in range(256):
            if peer.FORMATS[formatting](byte) != render(byte):
                fail("[peer] peer.py renders byte %d as %r with -f %s; the proxy prints %r"
                     % (byte, peer.FORMATS[formatting](byte), formatting, render(byte)))

    # A loop must be paced by a `read` or a positive `sleep:`; `sleep:0` would
    # spin as fast as the CPU and the socket allow, so it must be refused (and
    # must not count as pacing for the interactive /loop either).
    for steps in (["ping", "sleep:0", "loop"], ["sleep:0", "loop"]):
        try:
            peer.parse_steps(steps)
            fail("[peer] %s was accepted, but sleep:0 paces nothing" % " ".join(steps))
        except peer.StepError:
            pass
    for steps in (["ping", "sleep:0.2", "loop"], ["x:00", "read", "loop"]):
        try:
            peer.parse_steps(steps)
        except peer.StepError as error:
            fail("[peer] %s must stay valid: %s" % (" ".join(steps), error))
    if peer.paces([("sleep", 0.0)]) or not peer.paces([("sleep", 0.5)]):
        fail("[peer] only a positive sleep: may pace a loop")
    if not peer.paces([("read", None)]):
        fail("[peer] a read step must count as pacing a loop")

    check_fin_logged_before_shutdown(peer)

    try:
        peer.check_recipes()
    except ValueError as error:
        fail("[peer] %s" % error)
    # Print every recipe (output discarded), then report any failure once
    # stdout is back.
    failed = []
    with contextlib.redirect_stdout(io.StringIO()):
        for name in [None] + [recipe["name"] for recipe in peer.RECIPES]:
            if peer.main(["recipes"] + ([name] if name else [])) != 0:
                failed.append(name or "(list)")
    if failed:
        fail("[peer] `peer.py recipes NAME` failed for: %s" % ", ".join(failed))

    for recipe in peer.RECIPES:
        if recipe.get("ci"):
            run_peer_recipe(binary, peer, recipe)


def main():
    # Write each line out at once even when stdout is a pipe, as in CI. Block-
    # buffered, every result would appear only at exit, all with one timestamp
    # and after cargo's own output, and a job killed first would lose them all.
    sys.stdout.reconfigure(line_buffering=True)
    binary = binary_path()
    print("testing binary: " + binary)
    # One case per `--formatting` value: printing the payload in the requested
    # notation is the whole point of the tool, so every mode is exercised against
    # the real binary (the in-crate `tests::formatting` module pins the renderings).
    run_case(binary, "lowerhex", ":", RENDERINGS["lowerhex"])
    run_case(binary, "upperhex", "-", RENDERINGS["upperhex"])
    run_case(binary, "decimal", ":", RENDERINGS["decimal"])
    run_case(binary, "octal", ":", RENDERINGS["octal"])
    run_case(binary, "binary", ":", RENDERINGS["binary"])
    test_direction_markers_and_no_double_logging(binary)
    test_connection_id_tags(binary)
    test_no_connection_ids_flag(binary)
    test_no_close_summary_flag(binary)
    test_level_filters_payload(binary)
    test_hostname_remote(binary)
    test_http(binary)
    test_modbus(binary)
    test_unreachable_remote(binary)
    test_unresolvable_remote(binary)
    test_bind_failure(binary)
    test_self_target(binary)
    test_threads(binary)
    test_peer_recipes(binary)
    test_shutdown_signals(binary)
    test_ignored_signals_stay_ignored(binary)
    test_second_signal_forces_exit(binary)
    print("integration test passed")


if __name__ == "__main__":
    main()
