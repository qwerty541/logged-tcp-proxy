//! Pure command-line parsing: clap's range validation, defaults, value-enum names,
//! the `--remote-addr` grammar plus its error messages, and the startup check for a
//! remote that is the proxy itself. No sockets involved.

use crate::args::Arguments;
use crate::args::LoggingLevel;
use crate::args::PayloadFormattingKind;
use crate::args::TargetAddr;
use crate::args::TimestampPrecision;
use crate::args::remote_is_own_listener;
use std::net::SocketAddr;

/// `--timeout` is range-validated by clap: `0` and values large enough to overflow
/// the monotonic clock are rejected, a normal value parses, and omitting it yields
/// `None` (no timeout).
#[test]
fn timeout_argument_is_range_validated() {
    use clap::Parser;

    fn parse(extra: &[&str]) -> Result<Arguments, clap::Error> {
        let mut argv = vec!["logged_tcp_proxy", "-b", "127.0.0.1:0", "-r", "127.0.0.1:0"];
        argv.extend_from_slice(extra);
        Arguments::try_parse_from(argv)
    }

    assert_eq!(
        parse(&[]).expect("omitting --timeout should parse").timeout,
        None,
    );
    assert_eq!(
        parse(&["-t", "30"])
            .expect("a normal --timeout should parse")
            .timeout,
        Some(30),
    );
    assert!(parse(&["-t", "1"]).is_ok(), "the minimum (1) is accepted");
    assert!(
        parse(&["-t", "3153600000"]).is_ok(),
        "the maximum (~100 years) is accepted"
    );
    assert!(parse(&["-t", "0"]).is_err(), "0 is rejected");
    assert!(
        parse(&["-t", "3153600001"]).is_err(),
        "above the maximum is rejected"
    );
    assert!(
        parse(&["-t", "18446744073709551615"]).is_err(),
        "u64::MAX (which would overflow the clock) is rejected"
    );
}

/// `--max-connections` has a default and rejects 0 (which would accept nothing).
#[test]
fn max_connections_has_a_default_and_rejects_zero() {
    use clap::Parser;

    fn parse(extra: &[&str]) -> Result<Arguments, clap::Error> {
        let mut argv = vec!["logged_tcp_proxy", "-b", "127.0.0.1:0", "-r", "127.0.0.1:0"];
        argv.extend_from_slice(extra);
        Arguments::try_parse_from(argv)
    }

    assert_eq!(
        parse(&[])
            .expect("default max-connections should parse")
            .max_connections,
        512,
    );
    assert_eq!(
        parse(&["-m", "32"])
            .expect("an explicit max-connections should parse")
            .max_connections,
        32,
    );
    assert!(parse(&["-m", "0"]).is_err(), "0 is rejected");
}

/// Per-connection id tags are on by default and `--no-connection-ids` is the
/// opt-out: the flag takes no value and flips the positively-named
/// `connection_ids` field to `false`.
#[test]
fn connection_ids_default_on_with_no_connection_ids_opt_out() {
    use clap::Parser;

    fn parse(extra: &[&str]) -> Result<Arguments, clap::Error> {
        let mut argv = vec!["logged_tcp_proxy", "-b", "127.0.0.1:0", "-r", "127.0.0.1:0"];
        argv.extend_from_slice(extra);
        Arguments::try_parse_from(argv)
    }

    assert!(
        parse(&[])
            .expect("omitting --no-connection-ids should parse")
            .connection_ids,
        "connection ids must be enabled by default"
    );
    assert!(
        !parse(&["--no-connection-ids"])
            .expect("--no-connection-ids should parse")
            .connection_ids,
        "--no-connection-ids must disable connection ids"
    );
    assert!(
        !parse(&["-n"])
            .expect("the -n short flag should parse")
            .connection_ids,
        "-n is the short alias for --no-connection-ids",
    );
    assert!(
        parse(&["--no-connection-ids", "true"]).is_err(),
        "the flag takes no value"
    );
}

/// The close summary is on by default and `--no-close-summary` is the opt-out: the
/// flag takes no value and flips the positively-named `close_summary` field to
/// `false`.
#[test]
fn close_summary_default_on_with_no_close_summary_opt_out() {
    use clap::Parser;

    fn parse(extra: &[&str]) -> Result<Arguments, clap::Error> {
        let mut argv = vec!["logged_tcp_proxy", "-b", "127.0.0.1:0", "-r", "127.0.0.1:0"];
        argv.extend_from_slice(extra);
        Arguments::try_parse_from(argv)
    }

    assert!(
        parse(&[])
            .expect("omitting --no-close-summary should parse")
            .close_summary,
        "the close summary must be enabled by default"
    );
    assert!(
        !parse(&["--no-close-summary"])
            .expect("--no-close-summary should parse")
            .close_summary,
        "--no-close-summary must disable the close summary"
    );
    assert!(
        !parse(&["-x"])
            .expect("the -x short flag should parse")
            .close_summary,
        "-x is the short alias for --no-close-summary",
    );
    assert!(
        parse(&["--no-close-summary", "true"]).is_err(),
        "the flag takes no value"
    );
}

/// Every option's short flag, pinned to the letter it has always had.
///
/// The letters are written out in [`Arguments`] rather than derived, because a bare
/// `#[arg(short)]` takes its letter from the *field* name: renaming a field would
/// silently move a public flag (the long name can be pinned separately, so `--help`
/// need not even look different), or collide with another option. clap enforces
/// uniqueness only through a debug assertion, so a collision panics under
/// `cargo test` but a release build — which is what `cargo install` produces —
/// happily ships two options sharing a letter. This test is what fails if a letter
/// is changed, dropped or duplicated.
///
/// Every option is required to carry *both* forms, rather than only those that
/// happen to have a short being collected: skipping an option that lacks one would
/// let a new long-only (or short-only) option slip in silently, which would make
/// this test's promise — that the letter map below is the whole of it — untrue.
#[test]
fn short_flags_are_pinned_and_unique() {
    use clap::CommandFactory;

    let command = Arguments::command();
    let mut actual: Vec<(char, String)> = command
        .get_arguments()
        // The crate declares no positionals, and those carry neither form; skipping
        // them keeps this test about options.
        .filter(|argument| !argument.is_positional())
        .map(|argument| {
            let id = argument.get_id();
            let short = argument.get_short().unwrap_or_else(|| {
                panic!("option `{id}` has no short flag: every option in this CLI carries one")
            });
            let long = argument.get_long().unwrap_or_else(|| {
                panic!(
                    "option `-{short}` ({id}) has no long name: this CLI uses no short-only flags"
                )
            });
            (short, long.to_string())
        })
        .collect();
    actual.sort();

    // Only the options this crate declares: clap injects its own `-h` / `-V` later,
    // when the `Command` is built, so they are deliberately not listed here.
    let expected: Vec<(char, String)> = [
        ('b', "bind-listener-addr"),
        ('f', "formatting"),
        ('l', "level"),
        ('m', "max-connections"),
        ('n', "no-connection-ids"),
        ('p', "precision"),
        ('r', "remote-addr"),
        ('s', "separator"),
        ('t', "timeout"),
        ('w', "threads"),
        ('x', "no-close-summary"),
    ]
    .into_iter()
    .map(|(short, long)| (short, long.to_string()))
    .collect();

    assert_eq!(
        actual, expected,
        "the short flag of every option is part of the public CLI: update this list \
         only when the change is intended and documented"
    );

    // Guard the letters directly too, so a duplicate cannot be waved through by
    // being added to `expected` as well.
    let mut letters: Vec<char> = actual.iter().map(|(short, _)| *short).collect();
    let total = letters.len();
    letters.dedup();
    assert_eq!(
        letters.len(),
        total,
        "short flags must be unique; clap only catches duplicates in debug builds"
    );
}

/// The CLI value enums must expose exactly the value names the proxy has always
/// accepted. These names used to come from hand-written `ValueEnum`/`FromStr`/
/// `Display` impls and are now derived (`#[derive(ValueEnum)]` plus the
/// `argument_impl_*` macros). This test pins the derived `to_possible_value()`
/// names — and the `FromStr` → `Display` round-trip — to those exact strings, so a
/// casing change in the derive (e.g. clap's default kebab-case turning `LowerHex`
/// into `lower-hex`) can't silently break `--formatting lowerhex` or any other
/// documented value, or the matching `default_value` on `Arguments`.
#[test]
fn value_enum_names_match_documented_cli_values() {
    use clap::ValueEnum;

    macro_rules! check {
        ($ty:ty, $expected:expr) => {{
            let expected: Vec<String> = $expected.iter().map(|s: &&str| s.to_string()).collect();

            // `to_possible_value()` (now derived) must yield exactly the documented
            // names, in declaration order.
            let names: Vec<String> = <$ty>::value_variants()
                .iter()
                .map(|variant| variant.to_possible_value().unwrap().get_name().to_owned())
                .collect();
            assert_eq!(
                names, expected,
                concat!(
                    stringify!($ty),
                    ": possible-value names drifted from the documented CLI values"
                ),
            );

            // Each documented name must parse back (FromStr) and `Display` must
            // reproduce it unchanged.
            for name in &expected {
                let parsed = name.parse::<$ty>().expect(concat!(
                    stringify!($ty),
                    ": every documented value must parse via FromStr"
                ));
                assert_eq!(
                    parsed.to_string(),
                    *name,
                    concat!(stringify!($ty), ": Display must round-trip the value name"),
                );
            }
        }};
    }

    check!(
        LoggingLevel,
        &["trace", "debug", "info", "warn", "error", "off"]
    );
    check!(
        PayloadFormattingKind,
        &["decimal", "lowerhex", "upperhex", "binary", "octal"]
    );
    check!(
        TimestampPrecision,
        &["seconds", "milliseconds", "microseconds", "nanoseconds"]
    );
}

/// `--threads` has a default and is range-validated: `0` (which Tokio forbids) and
/// values above the cap are rejected, while the bounds and a normal value parse.
#[test]
fn threads_has_a_default_and_is_range_validated() {
    use clap::Parser;

    fn parse(extra: &[&str]) -> Result<Arguments, clap::Error> {
        let mut argv = vec!["logged_tcp_proxy", "-b", "127.0.0.1:0", "-r", "127.0.0.1:0"];
        argv.extend_from_slice(extra);
        Arguments::try_parse_from(argv)
    }

    assert_eq!(parse(&[]).expect("default threads should parse").threads, 4,);
    assert_eq!(
        parse(&["--threads", "16"])
            .expect("an explicit threads should parse")
            .threads,
        16,
    );
    assert_eq!(
        parse(&["-w", "16"])
            .expect("the -w short flag should parse")
            .threads,
        16,
        "-w is the short alias for --threads",
    );
    assert!(
        parse(&["--threads", "1"]).is_ok(),
        "the minimum (1) is accepted"
    );
    assert!(
        parse(&["--threads", "1024"]).is_ok(),
        "the maximum (1024) is accepted"
    );
    assert!(parse(&["--threads", "0"]).is_err(), "0 is rejected");
    assert!(
        parse(&["--threads", "1025"]).is_err(),
        "above the maximum is rejected"
    );
}

/// `--remote-addr` accepts either a literal `IP:port` (parsed straight to a socket
/// address, never resolved) or a `hostname:port` (kept as a name and resolved
/// lazily at connect time). Malformed values are rejected at parse time without any
/// DNS lookup, so this test needs no network.
#[test]
fn remote_addr_accepts_ip_and_hostname() {
    use clap::Parser;

    fn parse(remote: &str) -> Result<Arguments, clap::Error> {
        Arguments::try_parse_from(["logged_tcp_proxy", "-b", "127.0.0.1:0", "-r", remote])
    }

    // Literal IPv4 and bracketed IPv6 become `Socket` (no DNS involved).
    assert!(matches!(
        parse("127.0.0.1:8080")
            .expect("an IPv4 remote should parse")
            .remote_addr,
        TargetAddr::Socket(_)
    ));
    assert!(matches!(
        parse("[::1]:8080")
            .expect("a bracketed IPv6 remote should parse")
            .remote_addr,
        TargetAddr::Socket(_)
    ));

    // A hostname parses (offline) into `Named`, proving resolution is deferred.
    match parse("example.com:443")
        .expect("a hostname remote should parse")
        .remote_addr
    {
        TargetAddr::Named { host, port } => {
            assert_eq!(host, "example.com");
            assert_eq!(port, 443);
        }
        other => panic!("expected a Named target, got {other:?}"),
    }

    // Malformed remotes are rejected at parse time (no lookup needed).
    assert!(parse("example.com").is_err(), "a missing port is rejected");
    assert!(parse(":443").is_err(), "an empty host is rejected");
    assert!(
        parse("example.com:notaport").is_err(),
        "a non-numeric port is rejected"
    );
    assert!(
        parse("example.com:99999").is_err(),
        "an out-of-range port is rejected"
    );
    assert!(
        parse("2001:db8::1:9000").is_err(),
        "an unbracketed IPv6 literal is rejected (use [address]:port)"
    );

    // Regression guard: a *bracketed* IPv6 with an invalid port must be rejected for
    // the PORT, not misreported as an unbracketed-IPv6 mistake (the input already has
    // brackets). Assert the message via `FromStr` directly, since it is the message
    // that would regress if the host were inspected before the port.
    for bad in ["[::1]:99999", "[::1]:notaport"] {
        let err = bad
            .parse::<TargetAddr>()
            .expect_err("a bracketed IPv6 with a bad port must be rejected");
        assert!(
            err.contains("port"),
            "`{bad}` should report a port error, got: {err}"
        );
        assert!(
            !err.contains("bracketed"),
            "`{bad}` is already bracketed, so it must not report the unbracketed-IPv6 error, got: {err}"
        );
    }
}

/// A rejected `--remote-addr` must be explained by the *actual* problem. Two
/// classes of misleading message are guarded here: a value that already uses the
/// bracketed IPv6 form must never be told to add brackets, and a stray colon that
/// comes from something else (a pasted URL, an extra `:port`) must not be blamed
/// on IPv6 either. A genuinely unbracketed IPv6 literal must still get the
/// bracketing advice, since that is the one case where it is the right fix.
#[test]
fn remote_addr_errors_name_the_actual_problem() {
    fn err(value: &str) -> String {
        value
            .parse::<TargetAddr>()
            .expect_err("value must be rejected")
    }

    // Already bracketed, but the literal itself is malformed (bad hex group, a
    // scope/zone id, or simply not an address): blame the address, not the brackets.
    for value in [
        "[::g]:80",
        "[::1x]:80",
        "[fe80::1%eth0]:80",
        "[not-an-ip]:80",
    ] {
        let message = err(value);
        assert!(
            message.contains("not a valid IPv6 address"),
            "`{value}` should blame the IPv6 literal, got: {message}"
        );
        assert!(
            !message.contains("bracketed"),
            "`{value}` is already bracketed, so it must not advise bracketing, got: {message}"
        );
    }

    // Bracketed, but the port is missing or the bracket is never closed.
    let message = err("[::1]");
    assert!(
        message.contains("the port is missing"),
        "a bracketed address with no port should report the missing port, got: {message}"
    );
    let message = err("[::1:80");
    assert!(
        message.contains("never closed"),
        "an unclosed bracket should be reported as such, got: {message}"
    );

    // Bracketed with a bad port still blames the port (guards the original fix).
    for value in ["[::1]:99999", "[::1]:notaport", "[::1]:80:90"] {
        let message = err(value);
        assert!(
            message.contains("not a valid port number"),
            "`{value}` should blame the port, got: {message}"
        );
        assert!(
            !message.contains("bracketed"),
            "`{value}` must not advise bracketing, got: {message}"
        );
    }

    // A pasted URL is called out as a URL, not as an IPv6 mistake.
    for value in ["http://example.com:443", "tcp://1.2.3.4:80"] {
        let message = err(value);
        assert!(
            message.contains("not a URL"),
            "`{value}` should be reported as a URL, got: {message}"
        );
        assert!(
            !message.contains("bracketed"),
            "`{value}` must not advise IPv6 bracketing, got: {message}"
        );
    }

    // A stray extra colon that is not IPv6 gets a neutral message.
    let message = err("host:80:90");
    assert!(
        !message.contains("bracketed"),
        "`host:80:90` must not advise IPv6 bracketing, got: {message}"
    );

    // A genuinely unbracketed IPv6 literal still gets the bracketing advice.
    for value in ["2001:db8::1:9000", "::1", "fe80::1"] {
        let message = err(value);
        assert!(
            message.contains("bracketed `[address]:port`"),
            "`{value}` should advise the bracketed form, got: {message}"
        );
    }
}

/// `main` refuses a remote that is the proxy's own listener, and only one that
/// certainly is: a refused working setup would be worse than a missed loop. So the
/// same port on another host (a MODBUS gateway's usual setup), another address,
/// another interface, every remote behind a wildcard listener and every hostname
/// must pass.
#[test]
fn remote_pointing_at_the_proxy_itself_is_detected() {
    let cases = [
        // (--bind-listener-addr, --remote-addr, points at the proxy itself)
        ("127.0.0.1:20502", "127.0.0.1:20502", true),
        ("[::1]:20502", "[::1]:20502", true),
        ("10.0.0.5:502", "10.0.0.5:502", true),
        ("[fe80::1%2]:20502", "[fe80::1%2]:20502", true),
        // An IPv4-mapped IPv6 address is the IPv4 address it maps.
        ("127.0.0.1:20502", "[::ffff:127.0.0.1]:20502", true),
        ("[::ffff:127.0.0.1]:20502", "127.0.0.1:20502", true),
        ("127.0.0.1:20502", "127.0.0.1:20582", false),
        ("127.0.0.1:20502", "127.0.0.2:20502", false),
        ("127.0.0.1:20502", "localhost:20502", false),
        // The same link-local address on another interface is another host.
        ("[fe80::1%2]:20502", "[fe80::1%3]:20502", false),
        // Port 0 makes the OS pick the listener's port, never port 0 itself.
        ("127.0.0.1:0", "127.0.0.1:0", false),
        // A remote of `0.0.0.0` is not checked: which address it dials depends on the OS.
        ("127.0.0.1:20502", "0.0.0.0:20502", false),
        // Behind a wildcard listener nothing is certain: on macOS a server bound to
        // the loopback address itself shares the port and takes the connections.
        ("0.0.0.0:502", "10.0.0.7:502", false),
        ("0.0.0.0:20502", "127.0.0.1:20502", false),
        ("0.0.0.0:20502", "0.0.0.0:20502", false),
        ("[::]:20502", "[::1]:20502", false),
        ("[::]:20502", "127.0.0.1:20502", false),
    ];
    for (bind, remote, expected) in cases {
        let bind: SocketAddr = bind.parse().expect("the bind address parses");
        let remote: TargetAddr = remote.parse().expect("the remote address parses");
        assert_eq!(
            remote_is_own_listener(bind, &remote),
            expected,
            "-b {bind} -r {remote}"
        );
    }
}
