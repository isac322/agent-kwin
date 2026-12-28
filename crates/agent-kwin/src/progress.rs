//! Progress reports of the tool call running on this thread; no-ops outside a [`scope`]. Also
//! whether its client still waits for it.

use std::cell::RefCell;

use tokio_util::sync::CancellationToken;

pub type ReportFn = Box<dyn FnMut(f64, Option<f64>, Option<&str>) + Send>;

struct Scope {
    report: ReportFn,
    /// Raw progress of the previous report; a non-increasing value opens a phase.
    last_raw: f64,
    /// Emitted value the current phase's raw values are offset by.
    phase_base: f64,
    last_emitted: f64,
}

thread_local! {
    static SCOPE: RefCell<Option<Scope>> = const { RefCell::new(None) };
    static CANCEL: RefCell<Option<CancellationToken>> = const { RefCell::new(None) };
}

struct Reset;

impl Drop for Reset {
    fn drop(&mut self) {
        SCOPE.with_borrow_mut(|scope| *scope = None);
    }
}

/// Run `body` with its progress sent to `report`.
pub fn scope<T>(report: ReportFn, body: impl FnOnce() -> T) -> T {
    SCOPE.with_borrow_mut(|scope| {
        *scope = Some(Scope {
            report,
            last_raw: f64::NEG_INFINITY,
            phase_base: 0.0,
            last_emitted: f64::NEG_INFINITY,
        });
    });
    let _reset = Reset;
    body()
}

/// Run `body`, whose client can give it up through `token`.
pub fn cancellable<T>(token: CancellationToken, body: impl FnOnce() -> T) -> T {
    struct Clear;
    impl Drop for Clear {
        fn drop(&mut self) {
            CANCEL.set(None);
        }
    }
    CANCEL.set(Some(token));
    let _clear = Clear;
    body()
}

/// Completes once the client gave up the call that runs on this thread.
pub async fn cancelled() {
    match CANCEL.with_borrow(Clone::clone) {
        Some(token) => token.cancelled_owned().await,
        None => std::future::pending().await,
    }
}

/// Whether the client gave up the call that runs on this thread.
pub fn is_cancelled() -> bool {
    CANCEL.with_borrow(|token| token.as_ref().is_some_and(CancellationToken::is_cancelled))
}

/// Emit progress. A `progress` that does not exceed the previous one starts a new phase,
/// offset by the last emitted value, because MCP requires progress to increase.
pub fn report(progress: f64, total: Option<f64>, message: Option<&str>) {
    SCOPE.with_borrow_mut(|scope| {
        let Some(scope) = scope else { return };
        if progress <= scope.last_raw {
            scope.phase_base = scope.last_emitted.max(0.0);
        }
        scope.last_raw = progress;
        let value = scope.phase_base + progress;
        if value <= scope.last_emitted {
            return;
        }
        scope.last_emitted = value;
        (scope.report)(value, total.map(|total| scope.phase_base + total), message);
    });
}

#[cfg(test)]
mod tests {
    use std::sync::{Arc, Mutex};

    use super::*;

    type Reports = Vec<(f64, Option<f64>, Option<String>)>;

    fn reports_of(body: impl FnOnce()) -> Reports {
        let reports = Arc::new(Mutex::new(Vec::new()));
        let sink = Arc::clone(&reports);
        let push = move |value, total, message: Option<&str>| {
            sink.lock().unwrap().push((value, total, message.map(str::to_owned)));
        };
        scope(Box::new(push), body);
        let reports = reports.lock().unwrap();
        reports.clone()
    }

    #[test]
    fn a_new_phase_starts_where_the_last_one_ended() {
        let reports = reports_of(|| {
            // A gesture that counts its steps, then a burst that counts its frames.
            report(5.0, Some(10.0), Some("Swiping"));
            report(10.0, Some(10.0), Some("Swiping"));
            report(1.0, Some(2.0), Some("Frame 1/2"));
            report(2.0, Some(2.0), Some("Frame 2/2"));
        });
        let expected = [
            (5.0, 10.0, "Swiping"),
            (10.0, 10.0, "Swiping"),
            (11.0, 12.0, "Frame 1/2"),
            (12.0, 12.0, "Frame 2/2"),
        ];
        assert_eq!(
            reports,
            expected.map(|(value, total, text)| (value, Some(total), Some(text.to_owned())))
        );
    }

    #[test]
    fn a_value_that_does_not_increase_is_not_sent() {
        let reports = reports_of(|| {
            report(0.0, None, None);
            report(0.0, None, None);
            report(3.0, None, None);
            report(-1.0, None, None);
        });
        assert_eq!(reports, [(0.0, None, None), (3.0, None, None)]);
    }

    #[test]
    fn nothing_is_reported_outside_of_a_scope() {
        assert_eq!(reports_of(|| report(1.0, None, None)).len(), 1);
        // Neither a panic nor a report to the scope that ended.
        report(2.0, None, None);
        assert!(SCOPE.with_borrow(Option::is_none));
    }

    #[test]
    fn a_call_knows_that_its_client_gave_it_up() {
        assert!(!is_cancelled());
        let token = CancellationToken::new();
        cancellable(token.clone(), || {
            assert!(!is_cancelled());
            token.cancel();
            assert!(is_cancelled());
        });
        assert!(!is_cancelled());
    }
}
