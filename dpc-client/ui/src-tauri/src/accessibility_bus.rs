//! Whether the Linux webview (WebKitGTK) joins the accessibility bus.
//!
//! WebKitGTK describes the page to a screen reader over that bus. Its code for
//! a changed text selection reads past the end of an array when the text holds
//! characters outside Latin-1, and WebKitWebProcess aborts
//! (`AccessibilityObjectAtspi::selectionChanged`, seen in 2.52.6): a click beside
//! a chat's name was enough. So, before the webview is created, `apply` sets
//! `WEBKIT_A11Y_BUS_ADDRESS` to an empty value, which keeps WebKit off the bus,
//! when no screen reader is on. With a reader on, or when that cannot be told,
//! nothing is set: the reader must be able to read the window. A value the
//! person set is never touched; Windows and macOS are never touched.
//!
//! `org.a11y.Status.IsEnabled` is not asked: it stays true long after a reader
//! was closed, and other programs turn it on.
//!
//! `decide`, `reader_from` and `is_reader_process` are pure; the reads stay at
//! the edge.

#![cfg_attr(not(target_os = "linux"), allow(dead_code))]

pub const A11Y_BUS_VAR: &str = "WEBKIT_A11Y_BUS_ADDRESS";

/// The screen readers of a Linux desktop, by the name of their process.
const READER_PROCESSES: [&str; 2] = ["orca", "odilia"];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ScreenReader {
    On,
    Off,
    Unknown,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Decision {
    /// Windows or macOS: nothing is decided, nothing is set.
    NotLinux,
    /// The person set `WEBKIT_A11Y_BUS_ADDRESS`, an empty value included.
    SetByPerson(String),
    /// A screen reader is on: the window stays readable to it.
    KeepForReader,
    /// Whether a screen reader is on could not be told: nothing is changed.
    KeepUnknown,
    /// No screen reader is on: WebKit is kept off the accessibility bus.
    StayOff,
}

/// Whether a screen reader is on, from the running processes and from the
/// desktop's own switch (`screen-reader-enabled`); `None` is a failed read.
/// A reader started by hand leaves the switch off, so the switch alone never
/// says that there is none.
pub fn reader_from(process_runs: Option<bool>, desktop_switch: Option<bool>) -> ScreenReader {
    match (process_runs, desktop_switch) {
        (Some(true), _) | (_, Some(true)) => ScreenReader::On,
        (Some(false), _) => ScreenReader::Off,
        (None, _) => ScreenReader::Unknown,
    }
}

pub fn decide(is_linux: bool, set_by_person: Option<&str>, reader: ScreenReader) -> Decision {
    if !is_linux {
        return Decision::NotLinux;
    }
    if let Some(value) = set_by_person {
        return Decision::SetByPerson(value.to_string());
    }
    match reader {
        ScreenReader::On => Decision::KeepForReader,
        ScreenReader::Off => Decision::StayOff,
        ScreenReader::Unknown => Decision::KeepUnknown,
    }
}

/// The one line printed at start; None off Linux.
pub fn log_line(decision: &Decision) -> Option<String> {
    match decision {
        Decision::NotLinux => None,
        Decision::SetByPerson(value) => Some(format!(
            "DPC UI leaves the accessibility bus as set: {A11Y_BUS_VAR}={value}"
        )),
        Decision::KeepForReader => Some(
            "DPC UI stays readable to a screen reader: one is on".to_string(),
        ),
        Decision::KeepUnknown => Some(
            "DPC UI stays readable to a screen reader: whether one is on could not be told".to_string(),
        ),
        Decision::StayOff => Some(format!(
            "DPC UI keeps WebKit off the accessibility bus: no screen reader is on \
             ({A11Y_BUS_VAR}= ). Start the reader before this window to have it read"
        )),
    }
}

/// Whether `/proc/<pid>/comm` and `/proc/<pid>/cmdline` are those of a screen
/// reader. Orca is a Python script: until it renames itself its name stands in
/// the second argument (`python3 /usr/bin/orca`).
pub fn is_reader_process(comm: &str, cmdline: &[u8]) -> bool {
    if READER_PROCESSES.contains(&comm.trim()) {
        return true;
    }
    let mut args = cmdline
        .split(|b| *b == 0)
        .map(|a| String::from_utf8_lossy(a).into_owned());
    let base = |arg: String| arg.rsplit('/').next().unwrap_or_default().to_string();
    let program = args.next().map(base).unwrap_or_default();
    if READER_PROCESSES.contains(&program.as_str()) {
        return true;
    }
    program.starts_with("python")
        && args
            .find(|a| !a.starts_with('-'))
            .is_some_and(|script| READER_PROCESSES.contains(&base(script).as_str()))
}

/// The answer of `gsettings get`; None for anything but a boolean.
pub fn parse_switch(answer: &str) -> Option<bool> {
    answer.trim().parse().ok()
}

/// Whether a screen reader runs; None when `/proc` cannot be listed.
#[cfg(target_os = "linux")]
fn reader_process_runs() -> Option<bool> {
    let entries = std::fs::read_dir("/proc").ok()?;
    Some(entries.filter_map(|e| e.ok()).any(|e| {
        let is_pid = e.file_name().to_string_lossy().bytes().all(|b| b.is_ascii_digit());
        is_pid
            && is_reader_process(
                &std::fs::read_to_string(e.path().join("comm")).unwrap_or_default(),
                &std::fs::read(e.path().join("cmdline")).unwrap_or_default(),
            )
    }))
}

/// The desktop's screen-reader switch; None without `gsettings`, without the
/// GNOME schema, or when no answer comes within two seconds.
#[cfg(target_os = "linux")]
fn desktop_switch() -> Option<bool> {
    use std::io::Read;
    use std::process::{Command, Stdio};
    use std::time::{Duration, Instant};

    let mut child = Command::new("gsettings")
        .args(["get", "org.gnome.desktop.a11y.applications", "screen-reader-enabled"])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    let give_up = Instant::now() + Duration::from_secs(2);
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) if Instant::now() < give_up => std::thread::sleep(Duration::from_millis(5)),
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                return None;
            }
        }
    }
    let mut answer = String::new();
    child.stdout.take()?.read_to_string(&mut answer).ok()?;
    parse_switch(&answer)
}

/// Decide and set the variable. Call in `main` before any thread and before the
/// webview exists. Does nothing off Linux.
pub fn apply() {
    #[cfg(target_os = "linux")]
    {
        let set_by_person =
            std::env::var_os(A11Y_BUS_VAR).map(|v| v.to_string_lossy().into_owned());
        let reader = if set_by_person.is_none() {
            reader_from(reader_process_runs(), desktop_switch())
        } else {
            ScreenReader::Unknown
        };
        let decision = decide(true, set_by_person.as_deref(), reader);
        if decision == Decision::StayOff {
            std::env::set_var(A11Y_BUS_VAR, "");
        }
        if let Some(line) = log_line(&decision) {
            eprintln!("{line}");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn no_reader_keeps_webkit_off_the_bus() {
        assert_eq!(decide(true, None, ScreenReader::Off), Decision::StayOff);
    }

    #[test]
    fn a_reader_or_a_failed_read_changes_nothing() {
        assert_eq!(decide(true, None, ScreenReader::On), Decision::KeepForReader);
        assert_eq!(decide(true, None, ScreenReader::Unknown), Decision::KeepUnknown);
    }

    #[test]
    fn a_value_the_person_set_wins_even_when_it_is_empty() {
        for value in ["", "unix:path=/run/user/1000/at-spi/bus"] {
            for reader in [ScreenReader::On, ScreenReader::Off, ScreenReader::Unknown] {
                assert_eq!(
                    decide(true, Some(value), reader),
                    Decision::SetByPerson(value.to_string())
                );
            }
        }
    }

    #[test]
    fn nothing_is_decided_off_linux() {
        assert_eq!(decide(false, None, ScreenReader::Off), Decision::NotLinux);
        assert_eq!(decide(false, Some(""), ScreenReader::On), Decision::NotLinux);
        assert_eq!(log_line(&Decision::NotLinux), None);
    }

    #[test]
    fn a_reader_started_by_hand_counts_though_the_switch_is_off() {
        assert_eq!(reader_from(Some(true), Some(false)), ScreenReader::On);
        assert_eq!(reader_from(Some(true), None), ScreenReader::On);
    }

    #[test]
    fn the_switch_counts_before_the_reader_has_started() {
        assert_eq!(reader_from(Some(false), Some(true)), ScreenReader::On);
        assert_eq!(reader_from(None, Some(true)), ScreenReader::On);
    }

    #[test]
    fn a_desktop_without_the_switch_is_judged_by_its_processes() {
        assert_eq!(reader_from(Some(false), None), ScreenReader::Off);
        assert_eq!(reader_from(Some(false), Some(false)), ScreenReader::Off);
    }

    #[test]
    fn the_switch_alone_never_says_there_is_no_reader() {
        assert_eq!(reader_from(None, Some(false)), ScreenReader::Unknown);
        assert_eq!(reader_from(None, None), ScreenReader::Unknown);
    }

    #[test]
    fn a_reader_is_known_by_its_process() {
        assert!(is_reader_process("orca\n", b""));
        assert!(is_reader_process("odilia", b"/usr/bin/odilia\0"));
        assert!(is_reader_process("python3", b"/usr/bin/python3\0/usr/bin/orca\0--replace\0"));
        assert!(is_reader_process("python3.12", b"python3.12\0-P\0/usr/local/bin/orca\0"));
    }

    #[test]
    fn a_program_that_only_mentions_orca_is_not_a_reader() {
        assert!(!is_reader_process("vim", b"vim\0/home/me/orca\0"));
        assert!(!is_reader_process("orca-slicer", b"/opt/orca-slicer\0"));
        assert!(!is_reader_process("python3", b"python3\0train.py\0orca\0"));
        assert!(!is_reader_process("kworker/0:1", b""));
    }

    #[test]
    fn only_a_boolean_answer_is_an_answer() {
        assert_eq!(parse_switch("true\n"), Some(true));
        assert_eq!(parse_switch("false"), Some(false));
        assert_eq!(parse_switch(""), None);
        assert_eq!(parse_switch("No such schema"), None);
    }
}
