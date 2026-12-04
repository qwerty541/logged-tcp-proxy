//! Failure paths that must not panic: an unavailable listen address and an
//! unreachable remote, plus the stand-in for that remote (`dead_remote`).

use super::helpers::IO_TIMEOUT;
use super::helpers::LOOPBACK;
use super::helpers::TEST_MAX_CONNECTIONS;
use super::helpers::connect;
use super::helpers::dead_remote;
use super::helpers::spawn_proxy;
use super::helpers::test_arguments;
use crate::conn::initialize_tcp_listener;
use std::io;
use tokio::io::AsyncReadExt;
use tokio::net::TcpListener;
use tokio::net::TcpStream;
use tokio::time::timeout;

/// Binding the listener to an address that is already in use returns an error
/// instead of panicking, so the binary can exit cleanly on a fatal startup error.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn bind_failure_returns_error() {
    // Hold an active listener so the proxy's bind to the same address fails.
    let occupier = TcpListener::bind(LOOPBACK)
        .await
        .expect("failed to bind occupier");
    let in_use_addr = occupier.local_addr().expect("occupier local_addr");

    // `remote_addr` and the shutdown signal are irrelevant: the bind fails before any
    // connection is served or the shutdown is waited for.
    let result = initialize_tcp_listener(
        test_arguments(in_use_addr, in_use_addr, None, TEST_MAX_CONNECTIONS),
        std::future::pending(),
    )
    .await;

    assert!(
        result.is_err(),
        "binding to an in-use address should return an error, not panic"
    );
}

/// When the remote is unreachable, the proxy must not panic: it logs the failure
/// and closes the already-accepted client connection cleanly (the client's read
/// returns end-of-stream rather than hanging).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn unreachable_remote_closes_client_cleanly() {
    let dead = dead_remote().await;
    let proxy_addr = spawn_proxy(dead.addr).await;

    let mut client = connect(proxy_addr).await;
    let mut buffer = [0u8; 16];
    let read_length = timeout(IO_TIMEOUT, client.read(&mut buffer))
        .await
        .expect("client read timed out: proxy did not close the connection after a failed remote connect")
        .expect("client read errored");
    assert_eq!(
        read_length, 0,
        "expected end-of-stream after the proxy failed to reach the remote"
    );
}

/// The stand-in for a destination that is down refuses a connection, and promptly,
/// on every OS: every connect-failure test relies on it. A port held by a socket
/// that is only bound would fail this on macOS, which drops the connection attempt
/// instead of refusing it, so the connect would time out here.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn dead_remote_refuses_connections() {
    let dead = dead_remote().await;
    let error = timeout(IO_TIMEOUT, TcpStream::connect(dead.addr))
        .await
        .expect("connecting to the dead remote hung instead of being refused")
        .expect_err("connecting to the dead remote must fail");
    assert_eq!(
        error.kind(),
        io::ErrorKind::ConnectionRefused,
        "the dead remote must refuse the connection: {error}"
    );
}
