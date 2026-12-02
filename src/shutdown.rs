//! Shutdown signals: which signals stop the proxy, and how.
//!
//! The first shutdown signal stops the proxy cleanly: the listener stops accepting, and
//! when `main` then drops the runtime, every connection still open is interrupted and
//! logs its `(interrupted)` close summary. A second one, while that shutdown is still
//! under way, ends the process at once ([`force_exit`]).
//!
//! The shutdown signals are:
//!
//! - on Unix, SIGINT (Ctrl-C), SIGTERM (`kill`, `docker stop`, `systemctl stop`) and
//!   SIGHUP (the terminal was closed). SIGTERM and SIGHUP stay ignored when the proxy
//!   was started with them ignored, as `nohup` starts it with SIGHUP (see
//!   `unless_ignored`);
//! - on Windows, Ctrl-C, Ctrl-Break and closing the console window.
//!
//! They are listened for on a thread of their own, with a small runtime of its own, for
//! the whole run. The second signal has to be heard while the main thread cannot listen
//! for it: dropping the proxy's runtime waits for every connection task to be dropped and
//! for DNS lookups still in flight, and logging blocks for as long as the output does
//! (an output pipe that nobody reads).

use std::fmt;
use std::future::Future;
use std::io;
use std::process;
use std::sync::mpsc;
use std::thread;
use std::time::Duration;
use tokio::sync::oneshot;

/// A signal that asked the proxy to shut down.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum ShutdownSignal {
    /// Ctrl-C: SIGINT on Unix, `CTRL_C_EVENT` on Windows.
    Interrupt,
    /// SIGTERM: what `kill`, `docker stop` and `systemctl stop` send.
    #[cfg(unix)]
    Terminate,
    /// SIGHUP: the terminal was closed, or the SSH session ended.
    #[cfg(unix)]
    Hangup,
    /// Ctrl-Break (`CTRL_BREAK_EVENT`).
    #[cfg(windows)]
    Break,
    /// The console window was closed (`CTRL_CLOSE_EVENT`). Windows ends the process
    /// about 5 seconds later if it is still running, which leaves the clean shutdown
    /// enough time: tokio's handler does not return until then, and returning is what
    /// would end the process at once.
    #[cfg(windows)]
    ConsoleClose,
}

impl ShutdownSignal {
    /// The exit status of a forced exit on this signal ([`force_exit`]): the one the
    /// signal's default action would have left. On Unix that is death by the signal,
    /// which a shell reports as 128 + its number (130 for SIGINT, 143 for SIGTERM, 129
    /// for SIGHUP). On Windows it is `STATUS_CONTROL_C_EXIT`, the status Windows gives a
    /// console process that it ends on any of these events.
    pub(crate) fn forced_exit_status(self) -> i32 {
        #[cfg(unix)]
        {
            let number = match self {
                Self::Interrupt => libc::SIGINT,
                Self::Terminate => libc::SIGTERM,
                Self::Hangup => libc::SIGHUP,
            };
            128 + number
        }
        #[cfg(windows)]
        {
            // STATUS_CONTROL_C_EXIT (0xC000013A), as the `i32` that `process::exit`
            // takes and hands on to `ExitProcess` unchanged.
            0xC000_013A_u32 as i32
        }
    }
}

/// The signal's name, as the shutdown lines show it:
/// `Received shutdown signal (SIGTERM), stopping listener.`
impl fmt::Display for ShutdownSignal {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            #[cfg(unix)]
            Self::Interrupt => "SIGINT",
            #[cfg(windows)]
            Self::Interrupt => "Ctrl-C",
            #[cfg(unix)]
            Self::Terminate => "SIGTERM",
            #[cfg(unix)]
            Self::Hangup => "SIGHUP",
            #[cfg(windows)]
            Self::Break => "Ctrl-Break",
            #[cfg(windows)]
            Self::ConsoleClose => "console window closed",
        })
    }
}

/// How long [`force_exit`] waits for its warning to be logged before it exits anyway.
const FORCED_EXIT_LOG_WAIT: Duration = Duration::from_millis(100);

/// Start listening for shutdown signals, on a thread of its own, and return once they
/// are listened for. From then on, every shutdown signal stops the proxy cleanly
/// rather than by the signal's default action. A failure is returned before the thread
/// listens for anything, so the signals keep their default actions.
///
/// The returned future resolves with the first shutdown signal. The thread then keeps
/// listening, and a second shutdown signal ends the process ([`force_exit`]): once tokio
/// has listened for a signal, it captures that signal for the rest of the process, so
/// nothing else would ever act on it.
pub(crate) fn listen() -> io::Result<impl Future<Output = ShutdownSignal>> {
    let (listening_tx, listening_rx) = mpsc::channel();
    let (first_tx, first_rx) = oneshot::channel();
    thread::Builder::new()
        .name("shutdown-signals".to_string())
        .spawn(move || {
            // Listening needs a runtime with the I/O driver, which delivers the signals.
            let runtime = match tokio::runtime::Builder::new_current_thread()
                .enable_io()
                .build()
            {
                Ok(runtime) => runtime,
                Err(error) => {
                    let _ = listening_tx.send(Err(error));
                    return;
                }
            };
            runtime.block_on(async move {
                let mut signals = match Signals::listen() {
                    Ok(signals) => signals,
                    Err(error) => {
                        let _ = listening_tx.send(Err(error));
                        return;
                    }
                };
                let _ = listening_tx.send(Ok(()));
                // `main` drops the receiver only when it is exiting anyway, after a
                // startup failure, so a first signal nobody receives needs no handling.
                let _ = first_tx.send(signals.recv().await);
                force_exit(signals.recv().await);
            });
        })?;
    match listening_rx.recv() {
        Ok(listening) => listening?,
        Err(_) => {
            return Err(io::Error::other(
                "the shutdown-signal thread ended before it started listening",
            ));
        }
    }
    Ok(async move {
        match first_rx.await {
            Ok(signal) => signal,
            // Unreachable: the thread sends the first signal before anything else, and
            // after that it can only end the whole process. Were the thread to die
            // anyway, serving on is safer than stopping for a signal nobody sent.
            Err(_) => std::future::pending().await,
        }
    })
}

/// End the process at once, on a second shutdown signal. The shutdown the first one
/// started is abandoned, so connections still open get no close summary.
///
/// The warning is logged on a thread of its own and waited for at most
/// [`FORCED_EXIT_LOG_WAIT`]: logging blocks for as long as the output does, and output
/// that nobody reads is one of the reasons a shutdown hangs, so the exit must not wait
/// for the warning.
///
/// This is the only `process::exit` after startup, and it is not the end of a clean
/// shutdown: that one returns from `main`, whose runtime drop is what logs the
/// `(interrupted)` close summaries.
fn force_exit(signal: ShutdownSignal) -> ! {
    let (logged_tx, logged_rx) = mpsc::channel();
    // When the thread cannot start, `logged_tx` is dropped with it, and the wait below
    // ends at once.
    let _ = thread::Builder::new()
        .name("forced-exit-log".to_string())
        .spawn(move || {
            log::warn!("Received a second shutdown signal ({signal}), exiting immediately.");
            let _ = logged_tx.send(());
        });
    let _ = logged_rx.recv_timeout(FORCED_EXIT_LOG_WAIT);
    process::exit(signal.forced_exit_status())
}

/// The listeners for every shutdown signal: SIGINT, and SIGTERM and SIGHUP unless the
/// proxy was started with them ignored.
#[cfg(unix)]
struct Signals {
    interrupt: tokio::signal::unix::Signal,
    terminate: Option<tokio::signal::unix::Signal>,
    hangup: Option<tokio::signal::unix::Signal>,
}

#[cfg(unix)]
impl Signals {
    /// Listen for the shutdown signals. SIGINT is listened for even when it is ignored,
    /// as it always has been: a background job of a shell script starts with SIGINT
    /// ignored, and such scripts may stop the proxy with `kill -INT`.
    fn listen() -> io::Result<Self> {
        use tokio::signal::unix::SignalKind;
        use tokio::signal::unix::signal;
        Ok(Self {
            interrupt: signal(SignalKind::interrupt())?,
            terminate: unless_ignored(SignalKind::terminate())?,
            hangup: unless_ignored(SignalKind::hangup())?,
        })
    }

    /// The next shutdown signal. Cancel-safe, as each listener's `recv` is, so a signal
    /// that arrives while this is being dropped is reported by the next call.
    async fn recv(&mut self) -> ShutdownSignal {
        tokio::select! {
            _ = self.interrupt.recv() => ShutdownSignal::Interrupt,
            _ = recv_if_listening(&mut self.terminate) => ShutdownSignal::Terminate,
            _ = recv_if_listening(&mut self.hangup) => ShutdownSignal::Hangup,
        }
    }
}

/// A listener for `kind`, or none when the proxy was started with `kind` ignored.
///
/// Listening would undo the "ignore" for the rest of the process: tokio's handler
/// replaces it and never passes a signal on to it. A signal that has never stopped the
/// proxy would then start to — SIGHUP under `nohup`, whose whole point is that closing
/// the terminal does not stop the program.
#[cfg(unix)]
fn unless_ignored(
    kind: tokio::signal::unix::SignalKind,
) -> io::Result<Option<tokio::signal::unix::Signal>> {
    if is_ignored(kind.as_raw_value())? {
        Ok(None)
    } else {
        tokio::signal::unix::signal(kind).map(Some)
    }
}

/// Whether the process ignores `signal` (its disposition is `SIG_IGN`).
#[cfg(unix)]
fn is_ignored(signal: libc::c_int) -> io::Result<bool> {
    // SAFETY: `libc::sigaction` is a plain C struct, for which all zeroes is a valid
    // value. With a null new action, `sigaction()` changes nothing: it only writes the
    // current action into `current`, a valid and exclusively borrowed struct.
    let (result, current) = unsafe {
        let mut current: libc::sigaction = std::mem::zeroed();
        let result = libc::sigaction(signal, std::ptr::null(), &mut current);
        (result, current)
    };
    if result != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(current.sa_sigaction == libc::SIG_IGN)
}

/// The next signal on `listener`, or never when there is no listener.
#[cfg(unix)]
async fn recv_if_listening(listener: &mut Option<tokio::signal::unix::Signal>) {
    match listener {
        Some(listener) => {
            listener.recv().await;
        }
        None => std::future::pending().await,
    }
}

/// The listeners for every shutdown event: Ctrl-C, Ctrl-Break and closing the console
/// window. (Windows sends the logoff and system-shutdown events only to services.)
#[cfg(windows)]
struct Signals {
    ctrl_c: tokio::signal::windows::CtrlC,
    ctrl_break: tokio::signal::windows::CtrlBreak,
    ctrl_close: tokio::signal::windows::CtrlClose,
}

#[cfg(windows)]
impl Signals {
    /// Listen for the shutdown events.
    fn listen() -> io::Result<Self> {
        Ok(Self {
            ctrl_c: tokio::signal::windows::ctrl_c()?,
            ctrl_break: tokio::signal::windows::ctrl_break()?,
            ctrl_close: tokio::signal::windows::ctrl_close()?,
        })
    }

    /// The next shutdown event. Cancel-safe, as each listener's `recv` is, so an event
    /// that arrives while this is being dropped is reported by the next call.
    async fn recv(&mut self) -> ShutdownSignal {
        tokio::select! {
            _ = self.ctrl_c.recv() => ShutdownSignal::Interrupt,
            _ = self.ctrl_break.recv() => ShutdownSignal::Break,
            _ = self.ctrl_close.recv() => ShutdownSignal::ConsoleClose,
        }
    }
}
