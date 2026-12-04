mod args;
mod conn;
mod shutdown;
#[cfg(test)]
mod tests;

use args::Arguments;
use args::remote_is_own_listener;
use clap::CommandFactory;
use clap::Parser;
use clap::error::ErrorKind;
use conn::initialize_tcp_listener;

fn main() {
    let arguments = Arguments::parse();

    // A remote that is the proxy's own listener would loop every connection back into
    // the proxy: report it as the usage error it is, like any invalid argument (exit
    // status 2), before anything is bound.
    if remote_is_own_listener(arguments.bind_listener_addr, &arguments.remote_addr) {
        Arguments::command()
            .error(
                ErrorKind::ArgumentConflict,
                format!(
                    "--remote-addr {} points at the proxy itself (it listens on {}), so \
                     every connection would loop back into the proxy",
                    arguments.remote_addr, arguments.bind_listener_addr
                ),
            )
            .exit();
    }

    env_logger::builder()
        .parse_default_env()
        .filter_level(arguments.level.into())
        .format_target(false)
        .format_module_path(false)
        .format_timestamp(Some(From::from(arguments.precision)))
        .init();

    // Listen for the shutdown signals (Ctrl-C, SIGTERM, ...) before anything is bound,
    // so that from the `Listener bound` line on, every one of them stops the proxy
    // cleanly. Not listening for them is a startup failure, like a listener that cannot
    // be bound: the proxy could not be stopped cleanly.
    let shutdown_signal = match shutdown::listen() {
        Ok(shutdown_signal) => shutdown_signal,
        Err(error) => {
            log::error!("Failed to listen for shutdown signals: {error}");
            std::process::exit(1);
        }
    };

    // Build the multi-threaded Tokio runtime by hand (instead of via the
    // `#[tokio::main]` macro) so its worker-thread count comes from the `--threads`
    // CLI argument at startup rather than being fixed at compile time. A runtime that
    // fails to build is logged and the process exits non-zero.
    let runtime = match tokio::runtime::Builder::new_multi_thread()
        .worker_threads(arguments.threads as usize)
        .enable_all()
        .build()
    {
        Ok(runtime) => runtime,
        Err(error) => {
            log::error!("Failed to build the Tokio runtime: {error}");
            std::process::exit(1);
        }
    };

    // A fatal startup failure (e.g. the listener address is unavailable) is logged
    // inside `initialize_tcp_listener`; exit non-zero so callers/scripts notice.
    if runtime
        .block_on(initialize_tcp_listener(arguments, shutdown_signal))
        .is_err()
    {
        std::process::exit(1);
    }

    // After the first shutdown signal, `runtime` is dropped here, at the end of `main`,
    // and it must stay that way (no `shutdown_background()`, no `process::exit` on this
    // path): its drop cancels every connection still open, which is what logs each
    // one's `(interrupted)` close summary, and it waits for that before the process
    // exits. A second request to stop meanwhile ends the process from the signal thread
    // instead (see `shutdown::listen`), without waiting for any of it.
}
