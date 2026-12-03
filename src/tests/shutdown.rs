//! Shutdown signals: the names the shutdown lines show, the status a forced exit (a
//! second request to stop) leaves and which signals never force one, and that the
//! first signal stops the listener.
//!
//! No signal is sent here. Listening for one would capture it for the whole test
//! process, so the signals themselves, and the forced exit, are covered by the
//! black-box script (`scripts/integration_test.py`) instead.

use super::helpers::IO_TIMEOUT;
use super::helpers::LOOPBACK;
use super::helpers::TEST_MAX_CONNECTIONS;
use super::helpers::assert_round_trip;
use super::helpers::connect;
use super::helpers::spawn_echo_server;
use super::helpers::test_arguments;
use super::log_capture::captured_lines;
use super::log_capture::dump;
use super::log_capture::install_capturing_logger;
use crate::conn::serve_until_shutdown;
use crate::shutdown::ShutdownSignal;
use tokio::net::TcpListener;
use tokio::sync::oneshot;
use tokio::time::timeout;

/// The shutdown lines name a signal as the platform does: SIGINT, SIGTERM and SIGHUP on
/// Unix; the key or the event on Windows.
#[cfg(unix)]
#[test]
fn signals_are_named_as_the_platform_names_them() {
    assert_eq!(ShutdownSignal::Interrupt.to_string(), "SIGINT");
    assert_eq!(ShutdownSignal::Terminate.to_string(), "SIGTERM");
    assert_eq!(ShutdownSignal::Hangup.to_string(), "SIGHUP");
}

/// The shutdown lines name a signal as the platform does: SIGINT, SIGTERM and SIGHUP on
/// Unix; the key or the event on Windows.
#[cfg(windows)]
#[test]
fn signals_are_named_as_the_platform_names_them() {
    assert_eq!(ShutdownSignal::Interrupt.to_string(), "Ctrl-C");
    assert_eq!(ShutdownSignal::Break.to_string(), "Ctrl-Break");
    assert_eq!(
        ShutdownSignal::ConsoleClose.to_string(),
        "console window closed"
    );
}

/// A forced exit leaves the status a shell shows for a program that the signal ended:
/// on Unix, 128 + the signal's number. The statuses are spelled out, not computed from
/// `libc`'s constants as the code is: they are what users and scripts see, and POSIX
/// fixes these signal numbers. A hang-up never forces an exit, so it has no status.
#[cfg(unix)]
#[test]
fn forced_exit_status_is_what_a_shell_shows_and_a_hang_up_has_none() {
    assert_eq!(ShutdownSignal::Interrupt.forced_exit_status(), Some(130));
    assert_eq!(ShutdownSignal::Terminate.forced_exit_status(), Some(143));
    assert_eq!(ShutdownSignal::Hangup.forced_exit_status(), None);
}

/// A forced exit leaves the status Windows gives a console program that Ctrl-C or
/// Ctrl-Break ends: `STATUS_CONTROL_C_EXIT` (0xC000013A). Closing the console window is
/// a hang-up, which never forces an exit, so it has no status.
#[cfg(windows)]
#[test]
fn forced_exit_status_is_what_a_shell_shows_and_a_hang_up_has_none() {
    for signal in [ShutdownSignal::Interrupt, ShutdownSignal::Break] {
        assert_eq!(
            signal.forced_exit_status().map(|status| status as u32),
            Some(0xC000_013A),
            "the forced exit status on {signal}"
        );
    }
    assert_eq!(ShutdownSignal::ConsoleClose.forced_exit_status(), None);
}

/// The signal stopping the listener in `shutdown_signal_stops_the_listener`, and the
/// shutdown line it must log, spelled out.
#[cfg(unix)]
const STOPPED_BY: (ShutdownSignal, &str) = (
    ShutdownSignal::Terminate,
    "Received shutdown signal (SIGTERM), stopping listener.",
);
#[cfg(windows)]
const STOPPED_BY: (ShutdownSignal, &str) = (
    ShutdownSignal::Break,
    "Received shutdown signal (Ctrl-Break), stopping listener.",
);

/// The proxy serves until the first shutdown signal, then stops accepting:
/// `serve_until_shutdown` returns once that signal arrives, after logging the shutdown
/// line that names it. (Connections still open are left to the runtime, which
/// interrupts them as `main` drops it: see
/// `close_summary::connection_open_at_runtime_shutdown_is_summarized_as_interrupted`.)
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn shutdown_signal_stops_the_listener() {
    install_capturing_logger();

    let echo_addr = spawn_echo_server().await;
    let listener = TcpListener::bind(LOOPBACK)
        .await
        .expect("failed to bind proxy");
    let proxy_addr = listener.local_addr().expect("proxy local_addr");
    let (signal_tx, signal_rx) = oneshot::channel();
    let (signal, shutdown_line) = STOPPED_BY;
    let serving = tokio::spawn(serve_until_shutdown(
        listener,
        test_arguments(proxy_addr, echo_addr, None, TEST_MAX_CONNECTIONS),
        async {
            signal_rx
                .await
                .expect("the test dropped its shutdown signal")
        },
    ));

    // Serving until the signal arrives.
    let mut client = connect(proxy_addr).await;
    assert_round_trip(&mut client, b"served until the shutdown signal").await;
    assert!(
        !serving.is_finished(),
        "the proxy stopped before the signal"
    );

    signal_tx
        .send(signal)
        .expect("the proxy stopped waiting for the shutdown signal");
    timeout(IO_TIMEOUT, serving)
        .await
        .expect("the proxy did not stop on the shutdown signal")
        .expect("the proxy panicked");

    // Logged before `serve_until_shutdown` returned, so no wait is needed. The line has
    // no address of this test's own, but no other test stops a proxy this way.
    let lines = captured_lines();
    assert!(
        lines.iter().any(|line| line == shutdown_line),
        "no {shutdown_line:?} line; {}",
        dump(&lines)
    );
    drop(client);
}
