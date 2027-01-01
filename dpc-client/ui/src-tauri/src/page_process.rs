//! When the process that draws the page ends, the page is loaded again.
//!
//! On Linux the page lives in a process of its own (WebKitWebProcess). When it
//! aborted, the shell kept a dead window where nothing answered. Now the page is loaded again and says so
//! (`take_page_notice`). A page that keeps dying is not loaded forever: after
//! `MAX_RELOADS` in `WINDOW` a plain page says what happened and offers a link.
//! A voice recording runs in the shell, so it is stopped: no page is left that
//! shows the microphone is on.
//!
//! Windows and macOS are not handled here.

#![cfg_attr(not(target_os = "linux"), allow(dead_code))]

use std::collections::VecDeque;
use std::sync::Mutex;
use std::time::{Duration, Instant};

pub const MAX_RELOADS: usize = 3;
pub const WINDOW: Duration = Duration::from_secs(60);

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Ended {
    Crashed,
    OutOfMemory,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Answer {
    Reload,
    GiveUp,
}

/// The reloads of the last `WINDOW`, oldest first.
#[derive(Debug, Default)]
pub struct Reloads(VecDeque<Instant>);

impl Reloads {
    /// What to do about a page that ended at `now`; a reload is counted.
    pub fn on_end(&mut self, now: Instant) -> Answer {
        while self.0.front().is_some_and(|t| now.duration_since(*t) >= WINDOW) {
            self.0.pop_front();
        }
        if self.0.len() >= MAX_RELOADS {
            return Answer::GiveUp;
        }
        self.0.push_back(now);
        Answer::Reload
    }
}

/// What the loaded page tells the person.
pub fn notice(ended: Ended, recording_stopped: bool) -> String {
    let cause = match ended {
        Ended::Crashed => "The page of this window stopped unexpectedly",
        Ended::OutOfMemory => "The page of this window ran out of memory",
    };
    let recording = if recording_stopped { " The voice recording was stopped." } else { "" };
    format!("{cause} and was loaded again. Text you typed but did not send is lost.{recording}")
}

fn escape(text: &str) -> String {
    text.replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;").replace('"', "&quot;")
}

/// The plain page shown instead of one that keeps ending.
pub fn give_up_page(uri: &str) -> String {
    format!(
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\"><title>D-PC Messenger</title></head>\
         <body style=\"font:16px sans-serif;max-width:40em;margin:4em auto;padding:0 1em\">\
         <h1 style=\"font-size:1.3em\">The page of this window keeps stopping</h1>\
         <p>It was loaded again {MAX_RELOADS} times within a minute and stopped each time. \
         The backend is a separate process and is not affected.</p>\
         <p><a href=\"{}\">Load the page again</a></p></body></html>",
        escape(uri)
    )
}

static NOTICE: Mutex<Option<String>> = Mutex::new(None);

fn leave_notice(text: String) {
    if let Ok(mut slot) = NOTICE.lock() {
        *slot = Some(text);
    }
}

/// The words for the page that was just loaded again; each is given once.
#[tauri::command]
pub fn take_page_notice() -> Option<String> {
    NOTICE.lock().ok()?.take()
}

/// Watch the page of `window`.
#[cfg(target_os = "linux")]
pub fn watch(window: &tauri::WebviewWindow) -> tauri::Result<()> {
    use std::cell::RefCell;
    use webkit2gtk::{WebProcessTerminationReason as Reason, WebViewExt};

    window.with_webview(|platform| {
        let reloads = RefCell::new(Reloads::default());
        platform.inner().connect_web_process_terminated(move |view, reason| {
            let ended = match reason {
                // The shell ended it on purpose.
                Reason::TerminatedByApi => return,
                Reason::ExceededMemoryLimit => Ended::OutOfMemory,
                _ => Ended::Crashed,
            };
            let recording_stopped = crate::audio_recorder::stop_recording().is_ok();
            // Taken before the match: loading may end the page again at once.
            let answer = reloads.borrow_mut().on_end(Instant::now());
            match answer {
                Answer::Reload => {
                    eprintln!("DPC UI: the page's process ended ({reason:?}); the page is loaded again");
                    leave_notice(notice(ended, recording_stopped));
                    view.reload();
                }
                Answer::GiveUp => {
                    eprintln!(
                        "DPC UI: the page's process ended ({reason:?}) after {MAX_RELOADS} reloads \
                         within {} s; the page is not loaded again",
                        WINDOW.as_secs()
                    );
                    leave_notice(notice(ended, recording_stopped));
                    let uri = view.uri().unwrap_or_default();
                    view.load_alternate_html(&give_up_page(&uri), &uri, None);
                }
            }
        });
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_page_that_ends_once_is_loaded_again() {
        assert_eq!(Reloads::default().on_end(Instant::now()), Answer::Reload);
    }

    #[test]
    fn a_page_that_keeps_ending_is_given_up() {
        let start = Instant::now();
        let mut reloads = Reloads::default();
        for i in 0..MAX_RELOADS as u64 {
            assert_eq!(reloads.on_end(start + Duration::from_secs(i)), Answer::Reload);
        }
        assert_eq!(reloads.on_end(start + Duration::from_secs(10)), Answer::GiveUp);
        // The ends that were given up do not prolong the wait.
        assert_eq!(reloads.on_end(start + Duration::from_secs(59)), Answer::GiveUp);
        assert_eq!(reloads.on_end(start + WINDOW), Answer::Reload);
        assert_eq!(reloads.on_end(start + WINDOW), Answer::GiveUp);
    }

    #[test]
    fn ends_far_apart_are_always_loaded_again() {
        let start = Instant::now();
        let mut reloads = Reloads::default();
        for i in 0..20u32 {
            assert_eq!(reloads.on_end(start + WINDOW / 2 * i), Answer::Reload, "{i}");
        }
    }

    #[test]
    fn the_notice_names_the_cause_and_a_stopped_recording() {
        assert!(notice(Ended::Crashed, false).contains("stopped unexpectedly"));
        assert!(!notice(Ended::Crashed, false).contains("recording"));
        assert!(notice(Ended::OutOfMemory, true).contains("out of memory"));
        assert!(notice(Ended::OutOfMemory, true).contains("recording was stopped"));
    }

    #[test]
    fn a_notice_is_given_once() {
        leave_notice("a".into());
        leave_notice("b".into());
        assert_eq!(take_page_notice(), Some("b".to_string()));
        assert_eq!(take_page_notice(), None);
    }

    #[test]
    fn the_plain_page_links_back_and_escapes_the_address() {
        assert!(give_up_page("tauri://localhost/").contains("href=\"tauri://localhost/\""));
        assert!(give_up_page("http://x/?a=\"><b>&c").contains("href=\"http://x/?a=&quot;&gt;&lt;b&gt;&amp;c\""));
    }
}
