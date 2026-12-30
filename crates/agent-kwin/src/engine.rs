//! The automation engine: one method per tool, independent of the MCP server and the CLI.
//!
//! Argument errors are decided before the session is consulted, so a caller without a
//! session still learns how to fix its call, and before anything is changed.

use std::collections::BTreeMap;
use std::env;
use std::fs::{self, Permissions};
use std::os::unix::fs::{FileTypeExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::thread;
use std::time::{Duration, Instant};

use crate::a11y::{Accessibility, Reading};
use crate::clipboard;
use crate::dbus_call;
use crate::error::{Error, Result};
use crate::input::{EIS_DISCONNECTED_WARNING, InputBackend};
use crate::keymap::{Chord, check_typeable, modifier_keycodes};
use crate::kwin::{
    DesktopRefusal, GeometryReply, KWin, SetDesktopReply, select_one, select_windows,
    window_from_kwin,
};
use crate::models::{
    AccessibilityState, ActionBase, AppLaunchResult, AppLogResult, Capture, ClipboardText,
    ClipboardWriteResult, CloseConsent, CloseRefusal, DbusReply, DesktopList, Dispatch,
    ElementActResult, ElementAddress, ElementList, ElementWaitResult, Frame, HeldInput, HomeMode,
    InputBackendKind, KeyboardHoldPhase, KeyboardHoldResult, KeyboardPressResult,
    KeyboardTypeResult, PartialRect, PlaceApplied, PlaceBefore, Point, PointerClickResult,
    PointerDragResult, PointerHoldPhase, PointerHoldResult, PointerMoveRelativeResult,
    PointerMoveResult, PointerScrollResult, Rect, Retention, ScreenCaptureResult, ScreenSize,
    ScrollAxis, ScrollUnit, SessionInfo, SessionInfoResult, SessionKind, SessionStopResult, Target,
    ToolResult, TouchPinchResult, TouchSwipeResult, TouchTapResult, TypeMethod, UIElement, Wait,
    WaylandGlobals, Window, WindowCloseResult, WindowFocusResult, WindowList, WindowPlaceResult,
    WindowSelector,
};
use crate::process::{registry, temp_dir};
use crate::progress;
use crate::schema::{
    AppLaunchParams, AppLogParams, Call, ClipboardWriteParams, DbusCallParams, ElementActParams,
    ElementQueryParams, Gate, KeyboardHoldParams, KeyboardPressParams, KeyboardTypeParams,
    PointerClickParams, PointerDragParams, PointerHoldParams, PointerMoveParams,
    PointerMoveRelativeParams, PointerScrollParams, ScreenCaptureParams, SessionConnectParams,
    SessionStartParams, TouchPinchParams, TouchSwipeParams, TouchTapParams, WaylandListParams,
    WindowFocusParams, WindowPlaceParams,
};
use crate::screenshot::{
    capture_frame_burst, capture_screenshot, capture_window, reframe, to_frame,
};
use crate::session::{Session, SessionConfig, SessionEnv, Stopped, accessibility_enabled};
use crate::text::{bare_field, quoted, split_words, text_echo};
use crate::wayland_globals;

pub const SESSION_RUNNING_TEXT: &str = "Session already running.\nCall session_stop first.";
/// How long a compositor may take to answer before it counts as busy, not as gone.
const COMPOSITOR_ANSWER: Duration = Duration::from_secs(2);
/// The same after a failure, which must not take much longer because KWin hangs. The sockets of a
/// KWin that has ended tell at once.
const FAILED_ANSWER: Duration = Duration::from_millis(50);
pub const NO_SESSION_TEXT: &str = "No session running.\n\
     Call session_start (virtual) or session_connect (live desktop).";
pub const NO_INPUT_TEXT: &str = "No input backend (KWin EIS unavailable); \
     install kwin-common or reconnect.\n\
     Call session_stop, then session_start or session_connect again.";
pub const NO_CLIPBOARD_TEXT: &str = "Clipboard not enabled.\n\
     Pass enable_clipboard=true to session_start, or use session_connect \
     (clipboard is always enabled for live sessions).";

/// The supervisor's startup warning when it could not activate the AT-SPI bus.
/// How long `window_place` waits for a requested frame to be committed.
const PLACE_SETTLE: Duration = Duration::from_millis(500);
const LIVE_GONE_TEXT: &str = "KWin of the connected desktop is gone.\n\
     Call session_stop, then session_connect again.";
/// How long the supervisor may take to tell how a KWin ended that is gone.
const DEATH_REPORT: Duration = Duration::from_secs(1);
const DEATH_POLL: Duration = Duration::from_millis(20);
/// How long an app gets to handle the last input before the session goes away.
const INPUT_SETTLE: Duration = Duration::from_millis(50);
const PLACE_POLL: Duration = Duration::from_millis(15);
/// The most contacts libeis 1.6 lets a device have down (`EIS_MAX_TOUCHES`); with one more KWin
/// closes the input connection.
const MAX_FINGERS: i64 = 16;
const A11Y_ACTIVATION_FAILED: &str =
    "AT-SPI bus activation failed, accessibility tools may be unavailable";

fn ended_text(death: &str) -> String {
    format!("The session ended: {death}.\nCall session_start to begin a new one.")
}

/// The one window a `window_close` selector names, as the consent prompt shows it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CloseTarget {
    pub window_id: String,
    pub app_id: String,
    pub caption: String,
    pub closeable: bool,
}

pub struct Engine {
    /// Bound of the long edge of every saved image in pixels; 0 keeps full resolution.
    screenshot_max_edge: i64,
    session: Option<Session>,
    input: Option<InputBackend>,
    a11y: Accessibility,
    clipboard_enabled: bool,
    // What session_start/session_connect decided, reported by session_info.
    retention: Retention,
    screen: Option<ScreenSize>,
    accessibility: AccessibilityState,
    session_warnings: Vec<String>,
    eis_lost: bool,
    /// How the session ended, where the session itself does not tell.
    ended: Option<String>,
}

impl Engine {
    pub fn new(screenshot_max_edge: i64) -> Result<Self> {
        if screenshot_max_edge < 0 {
            return Err(Error::Invalid(format!(
                "screenshot_max_edge must be 0 or positive, got {screenshot_max_edge}"
            )));
        }
        Ok(Self {
            screenshot_max_edge,
            session: None,
            input: None,
            a11y: Accessibility::new(),
            clipboard_enabled: false,
            retention: Retention::default(),
            screen: None,
            accessibility: AccessibilityState::On,
            session_warnings: Vec::new(),
            eis_lost: false,
            ended: None,
        })
    }

    /// An engine whose session ended in another process.
    pub fn after(death: String) -> Result<Self> {
        Ok(Self { ended: Some(death), ..Self::new(0)? })
    }

    /// Run one tool. `consent` is what the caller's consent step for `window_close`
    /// concluded, or `NotRequired` when there was none.
    pub fn execute(&mut self, call: Call, consent: CloseConsent) -> Result<ToolResult> {
        // An earlier session has nothing to do with why another one does not start.
        let starts = matches!(call, Call::SessionStart(_) | Call::SessionConnect(_));
        let result = self.run(call, consent);
        if starts { result } else { result.map_err(|error| self.explain(error)) }
    }

    fn run(&mut self, call: Call, consent: CloseConsent) -> Result<ToolResult> {
        Ok(match call {
            Call::SessionStart(params) => ToolResult::SessionInfo(self.session_start(params)?),
            Call::SessionConnect(params) => ToolResult::SessionInfo(self.session_connect(params)?),
            Call::SessionStop(_) => ToolResult::SessionStopResult(self.session_stop()),
            Call::SessionInfo(_) => ToolResult::SessionInfoResult(self.session_info()),
            Call::AppLaunch(params) => ToolResult::AppLaunchResult(self.app_launch(params)?),
            Call::AppLog(params) => ToolResult::AppLogResult(self.app_log(params)?),
            Call::ScreenCapture(params) => {
                ToolResult::ScreenCaptureResult(self.screen_capture(params)?)
            }
            Call::ElementQuery(params) => ToolResult::ElementList(self.element_query(params)?),
            Call::ElementAct(params) => ToolResult::ElementActResult(self.element_act(params)?),
            Call::WindowList(params) => ToolResult::WindowList(self.window_list(params.filter)?),
            Call::DesktopList(_) => ToolResult::DesktopList(self.desktop_list()?),
            Call::WindowFocus(params) => ToolResult::WindowFocusResult(self.window_focus(params)?),
            Call::WindowPlace(params) => ToolResult::WindowPlaceResult(self.window_place(params)?),
            Call::WindowClose(params) => ToolResult::WindowCloseResult(self.window_close(
                &params.window,
                params.capture.as_ref(),
                consent,
            )?),
            Call::PointerClick(params) => {
                ToolResult::PointerClickResult(self.pointer_click(params)?)
            }
            Call::PointerMove(params) => ToolResult::PointerMoveResult(self.pointer_move(params)?),
            Call::PointerMoveRelative(params) => {
                ToolResult::PointerMoveRelativeResult(self.pointer_move_relative(params)?)
            }
            Call::PointerScroll(params) => {
                ToolResult::PointerScrollResult(self.pointer_scroll(params)?)
            }
            Call::PointerDrag(params) => ToolResult::PointerDragResult(self.pointer_drag(params)?),
            Call::PointerHold(params) => ToolResult::PointerHoldResult(self.pointer_hold(params)?),
            Call::KeyboardPress(params) => {
                ToolResult::KeyboardPressResult(self.keyboard_press(params)?)
            }
            Call::KeyboardType(params) => {
                ToolResult::KeyboardTypeResult(self.keyboard_type(params)?)
            }
            Call::KeyboardHold(params) => {
                ToolResult::KeyboardHoldResult(self.keyboard_hold(params)?)
            }
            Call::TouchTap(params) => ToolResult::TouchTapResult(self.touch_tap(params)?),
            Call::TouchSwipe(params) => ToolResult::TouchSwipeResult(self.touch_swipe(params)?),
            Call::TouchPinch(params) => ToolResult::TouchPinchResult(self.touch_pinch(params)?),
            Call::ClipboardRead(_) => ToolResult::ClipboardText(self.clipboard_read()?),
            Call::ClipboardWrite(params) => {
                ToolResult::ClipboardWriteResult(self.clipboard_write(params)?)
            }
            Call::DbusCall(params) => ToolResult::DbusReply(self.dbus_call(params)?),
            Call::WaylandList(params) => ToolResult::WaylandGlobals(self.wayland_list(params)?),
        })
    }

    // -- Gates ---------------------------------------------------------------

    /// The check a front end makes before it runs a tool's body. The body checks again, after
    /// its arguments.
    pub fn gate(&mut self, gate: Gate) -> Result<()> {
        match gate {
            Gate::None => return Ok(()),
            Gate::NoSession => return self.require_no_session(),
            Gate::Session | Gate::Input | Gate::Clipboard => {}
        }
        self.require_session()?;
        let missing = match gate {
            Gate::Input if self.input.is_none() => NO_INPUT_TEXT,
            Gate::Clipboard if !self.clipboard_enabled => NO_CLIPBOARD_TEXT,
            _ => return Ok(()),
        };
        Err(self.explain(Error::runtime(missing)))
    }

    /// Whether a session exists and its compositor still runs.
    pub fn is_running(&mut self) -> bool {
        self.require_session().is_ok()
    }

    fn require_session(&mut self) -> Result<&mut Session> {
        if let Some(death) = self.death() {
            return Err(Error::Runtime(ended_text(&death)));
        }
        self.session.as_mut().ok_or_else(|| Error::runtime(NO_SESSION_TEXT))
    }

    /// How the session ended, if it did without `session_stop`.
    pub fn death(&mut self) -> Option<String> {
        self.session.as_mut().and_then(Session::death).or_else(|| self.ended.clone())
    }

    /// [`Self::death`] once something hints at it. The supervisor may need a moment to notice, or
    /// be unable to.
    fn find_death(&mut self) -> Option<String> {
        if self.death().is_none() && !self.is_live() && self.compositor_is_gone(FAILED_ANSWER) {
            let deadline = Instant::now() + DEATH_REPORT;
            while self.death().is_none() && Instant::now() < deadline {
                thread::sleep(DEATH_POLL);
            }
            if self.death().is_none() {
                self.ended = Some("KWin is gone".to_owned());
            }
        }
        self.death()
    }

    fn compositor_is_gone(&self, limit: Duration) -> bool {
        self.session
            .as_ref()
            .is_some_and(|session| clipboard::compositor_is_gone(&session.env(), limit))
    }

    /// `error`, and that the session ended, if that is why the operation failed.
    fn explain(&mut self, error: Error) -> Error {
        let Error::Runtime(text) = error else { return error };
        let reason = match self.find_death() {
            Some(death) => ended_text(&death),
            None if self.is_live() && self.compositor_is_gone(FAILED_ANSWER) => {
                LIVE_GONE_TEXT.to_owned()
            }
            None => return Error::Runtime(text),
        };
        Error::Runtime(if text == reason { text } else { format!("{}\n{reason}", text.trim_end()) })
    }

    /// Whether the current session keeps a new one from starting. A virtual one whose compositor
    /// is gone does not, although its supervisor may still be shutting the rest down.
    pub fn blocks_start(&mut self) -> bool {
        let Ok(session) = self.require_session() else { return false };
        session.kind() == SessionKind::Live || !self.compositor_is_gone(COMPOSITOR_ANSWER)
    }

    fn require_no_session(&mut self) -> Result<()> {
        if self.blocks_start() {
            return Err(Error::runtime(SESSION_RUNNING_TEXT));
        }
        Ok(())
    }

    fn require_input(&mut self) -> Result<&mut InputBackend> {
        self.require_session()?;
        self.input.as_mut().ok_or_else(|| Error::runtime(NO_INPUT_TEXT))
    }

    fn require_clipboard(&mut self) -> Result<SessionEnv> {
        let env = self.require_session()?.env();
        if !self.clipboard_enabled {
            return Err(Error::runtime(NO_CLIPBOARD_TEXT));
        }
        Ok(env)
    }

    fn kwin(&mut self) -> Result<KWin> {
        Ok(KWin::new(&self.require_session()?.info().dbus_address))
    }

    // -- State for the front ends --------------------------------------------

    pub fn is_live(&self) -> bool {
        self.session.as_ref().is_some_and(|session| session.kind() == SessionKind::Live)
    }

    /// Whether there is anything for `session_stop` to do.
    pub fn has_session(&self) -> bool {
        self.session.is_some()
    }

    pub fn launched_pids(&mut self) -> Vec<i64> {
        let apps = self.session.as_mut().map(Session::apps).unwrap_or_default();
        apps.into_iter().map(|app| app.pid).collect()
    }

    pub fn screenshot_dir(&self) -> Option<PathBuf> {
        self.session.as_ref().map(|session| session.info().screenshot_dir.clone())
    }

    // -- Shared steps --------------------------------------------------------

    /// Turn targets into global points, resolving every element in one request.
    ///
    /// A `Point` passes through. An `ElementPoint` re-reads its element's live rect and aims
    /// at its centre plus `(dx, dy)`.
    fn resolve_targets<const N: usize>(
        &mut self,
        targets: [&Target; N],
    ) -> Result<[(Point, Option<UIElement>); N]> {
        let mut refs: Vec<String> = Vec::new();
        for target in targets {
            if let Target::Element(element) = target {
                self.a11y.check_ref(&element.r#ref)?;
                if !refs.contains(&element.r#ref) {
                    refs.push(element.r#ref.clone());
                }
            }
        }
        let elements = if refs.is_empty() {
            Vec::new()
        } else {
            let env = self.require_session()?.env();
            self.a11y.resolve(&env, &refs)?
        };
        let mut resolved = std::array::from_fn(|_| (Point { x: 0, y: 0 }, None));
        for (slot, target) in resolved.iter_mut().zip(targets) {
            *slot = aim(target, &elements)?;
        }
        Ok(resolved)
    }

    /// The frames `capture` asks for, taken after the action committed.
    ///
    /// A capture failure cannot undo the action, so it becomes a warning instead of an error
    /// that would invite a duplicate retry.
    fn capture(&mut self, capture: Option<&Capture>, warnings: &mut Vec<String>) -> Vec<Frame> {
        let Some(capture) = capture.filter(|capture| !capture.delays_ms.is_empty()) else {
            return Vec::new();
        };
        self.capture_frames(capture).unwrap_or_else(|error| {
            let error = self.explain(error);
            warnings.push(format!("frame capture failed after the action: {error}"));
            Vec::new()
        })
    }

    fn capture_frames(&mut self, capture: &Capture) -> Result<Vec<Frame>> {
        let max_edge = capture.max_edge.unwrap_or(self.screenshot_max_edge);
        let info = self.require_session()?.info();
        capture_frame_burst(
            info,
            &capture.delays_ms,
            capture.include_cursor,
            capture.region,
            max_edge,
        )?
        .into_iter()
        .map(|(delay_ms, path, mapping)| to_frame(&path, &mapping, Some(delay_ms)))
        .collect()
    }

    /// Dispatch pending EIS events; the warnings name held input KWin dropped.
    fn revalidate(&mut self) -> Vec<String> {
        let warnings = self.input.as_mut().map(InputBackend::revalidate).unwrap_or_default();
        if warnings.iter().any(|warning| warning == EIS_DISCONNECTED_WARNING) {
            self.eis_lost = true;
        }
        warnings
    }

    /// Gate an input tool and revalidate held state before it sends anything.
    fn input_prologue(&mut self) -> Result<Vec<String>> {
        self.require_input()?;
        Ok(self.revalidate())
    }

    /// Capture frames, then report held input as it is after the action.
    fn input_epilogue(
        &mut self,
        tool: &str,
        at: Option<Point>,
        element: Option<UIElement>,
        mut warnings: Vec<String>,
        capture: Option<&Capture>,
    ) -> ActionBase {
        let frames = self.capture(capture, &mut warnings);
        warnings.extend(self.revalidate());
        let held = self.held();
        ActionBase { tool: tool.to_owned(), at, element, frames, held, warnings }
    }

    fn held(&self) -> HeldInput {
        self.input.as_ref().map(InputBackend::held).unwrap_or_default()
    }

    // -- Session -------------------------------------------------------------

    /// Start an isolated virtual KWin Wayland session (one at a time).
    fn session_start(&mut self, params: SessionStartParams) -> Result<SessionInfo> {
        const TOTAL_STEPS: f64 = 4.0;
        check_session_start(&params)?;
        self.require_no_session()?;
        // Whatever an earlier session that crashed left behind is bound to that session's bus.
        let leftovers = self.reset_session_state();

        let SessionStartParams {
            screen_width,
            screen_height,
            enable_clipboard,
            home,
            retention,
            output_count,
            enable_xwayland,
        } = params;
        let config = SessionConfig {
            screen_width,
            screen_height,
            enable_clipboard,
            home,
            retention,
            output_count,
            enable_xwayland,
            ..SessionConfig::default()
        };
        // Nothing after this step can fail, so a failed start leaves no session behind.
        let session = Session::start_virtual(config, TOTAL_STEPS)?;
        let dbus_address = session.info().dbus_address.clone();
        let mut warnings = leftovers;
        warnings.extend_from_slice(&session.info().startup_warnings);
        self.session = Some(session);
        self.clipboard_enabled = enable_clipboard;
        self.retention = retention;
        // Virtual sessions pin KWin's keymap to US.
        self.connect_input(&dbus_address, true, &mut warnings);
        // The supervisor switches IsEnabled on; report what the bus actually says, so a failed
        // switch is not claimed as "on" (its own warning is already in the startup warnings).
        self.accessibility = if warnings.iter().any(|w| w.contains(A11Y_ACTIVATION_FAILED)) {
            AccessibilityState::Unavailable
        } else {
            match accessibility_enabled(&dbus_address) {
                Ok(true) => AccessibilityState::On,
                Ok(false) => AccessibilityState::Off,
                Err(error) => {
                    warnings.push(format!("org.a11y.Status unavailable ({error})"));
                    AccessibilityState::Unavailable
                }
            }
        };
        self.screen = if output_count == 1 {
            Some(ScreenSize { width: screen_width, height: screen_height })
        } else {
            workspace_screen_size(&dbus_address, &mut warnings)
        };
        self.session_warnings = warnings;
        progress::report(TOTAL_STEPS, Some(TOTAL_STEPS), Some("Input backend ready"));
        self.describe_session()
    }

    fn connect_input(&mut self, dbus_address: &str, us_layout: bool, warnings: &mut Vec<String>) {
        match InputBackend::new(dbus_address, us_layout) {
            Ok(input) => self.input = Some(input),
            Err(error) => warnings.push(format!("No input backend available ({error})")),
        }
    }

    /// Attach to an already running KWin session (the real desktop or a container).
    fn session_connect(&mut self, params: SessionConnectParams) -> Result<SessionInfo> {
        let SessionConnectParams { dbus_address, wayland_display, enable_accessibility, retention } =
            params;
        if retention.home {
            return Err(Error::invalid(
                "retention.home is not available on session_connect: live sessions use \
                 the host HOME.\nDrop retention.home.",
            ));
        }
        self.require_no_session()?;

        let dbus_address = or_env(dbus_address, "DBUS_SESSION_BUS_ADDRESS").ok_or_else(|| {
            Error::runtime(
                "No D-Bus address available. Provide dbus_address parameter \
                 or ensure $DBUS_SESSION_BUS_ADDRESS is set.",
            )
        })?;
        let wayland_display = or_env(wayland_display, "WAYLAND_DISPLAY").ok_or_else(|| {
            Error::runtime(
                "No Wayland display available. Provide wayland_display parameter \
                 or ensure $WAYLAND_DISPLAY is set.",
            )
        })?;
        dbus_call::require_service(&dbus_address, "org.kde.KWin").map_err(|error| {
            Error::Runtime(format!("Cannot reach KWin on D-Bus ({dbus_address}): {error}"))
        })?;
        progress::report(1.0, Some(3.0), Some("KWin reachable on D-Bus"));
        check_wayland_display(&wayland_display).map_err(|why| {
            Error::Runtime(format!("Cannot reach Wayland display ({wayland_display}): {why}"))
        })?;
        progress::report(2.0, Some(3.0), Some("Wayland display reachable"));
        // Only now: a failed attempt leaves a crashed session to session_stop.
        let leftovers = self.reset_session_state();

        let screenshot_dir = tempfile::Builder::new()
            .prefix("agent-kwin-screenshots-")
            .permissions(Permissions::from_mode(0o700))
            .tempdir_in(temp_dir()?)?;
        // Record the removable screenshot dir so the exit path (when it cannot run
        // session_stop) mirrors session_stop's retention semantics: a retained dir is the
        // caller's to keep, so it is not recorded.
        if !retention.artifacts {
            registry().register_temp_dir(screenshot_dir.path())?;
        }
        let mut session = Session::connect_live(
            dbus_address.clone(),
            wayland_display,
            screenshot_dir.keep(),
            retention,
        );
        let mut warnings = leftovers;
        self.connect_input(&dbus_address, false, &mut warnings);
        self.accessibility =
            live_accessibility(&mut session, &dbus_address, enable_accessibility, &mut warnings);
        self.session = Some(session);
        self.retention = retention;
        self.clipboard_enabled = true;
        self.screen = workspace_screen_size(&dbus_address, &mut warnings);
        self.session_warnings = warnings;
        progress::report(3.0, Some(3.0), Some("Input backend ready"));
        self.describe_session()
    }

    /// The current session as session_start, session_connect and session_info report it.
    fn describe_session(&mut self) -> Result<SessionInfo> {
        let session = self.require_session()?;
        let kind = session.kind();
        let info = session.info();
        let wayland_socket = info.wayland_socket.clone();
        let dbus_address = info.dbus_address.clone();
        let home_dir = info.home_dir.as_deref().map(path_text);
        let x11_display = info.x11_display.clone();
        let artifacts_dir = path_text(&info.screenshot_dir);
        let loss = session.loss();
        let mut warnings = self.session_warnings.clone();
        warnings.extend(loss.map(str::to_owned));
        let has_input = self.input.is_some() && !self.eis_lost;
        Ok(SessionInfo {
            kind,
            wayland_socket,
            dbus_address,
            screen: self.screen,
            home_dir,
            x11_display,
            retention: self.retention,
            artifacts_dir,
            input_backend: has_input.then_some(InputBackendKind::Eis),
            clipboard: self.clipboard_enabled,
            accessibility: self.accessibility,
            warnings,
        })
    }

    /// Returns a warning for each temporary path that could not be removed.
    fn reset_session_state(&mut self) -> Vec<String> {
        self.a11y.reset();
        // A session that died on its own is still here, with its files and its apps.
        let leftovers =
            self.session.take().map(|mut session| session.stop().warnings).unwrap_or_default();
        self.input = None;
        self.clipboard_enabled = false;
        self.retention = Retention::default();
        self.screen = None;
        self.accessibility = AccessibilityState::On;
        self.session_warnings = Vec::new();
        self.eis_lost = false;
        self.ended = None;
        leftovers
    }

    /// End the current session, releasing held input. Idempotent.
    pub fn session_stop(&mut self) -> SessionStopResult {
        let mut warnings = self.revalidate();
        let death = self.death_after_revalidation();
        let ended = death.as_ref().map(|death| format!("the session had already ended: {death}"));
        let Some(mut session) = self.session.take() else {
            self.ended = None;
            return SessionStopResult {
                stopped: false,
                kind: None,
                kept: Default::default(),
                released: HeldInput::default(),
                warnings: ended.into_iter().collect(),
            };
        };
        let mut released = HeldInput::default();
        if let Some(input) = &mut self.input {
            // revalidate() reports the loss once; the stop still states it.
            if self.eis_lost && !warnings.iter().any(|w| w == EIS_DISCONNECTED_WARNING) {
                warnings.push(EIS_DISCONNECTED_WARNING.to_owned());
            }
            released = input.release_all();
            input.close();
            if ended.is_some() {
                // Nothing was left to release, and nobody keeps it pressed.
                released = HeldInput::default();
                warnings.clear();
            }
            // GTK 3 crashes when the last accessibility client leaves while it is still handling
            // the events just sent.
            thread::sleep(INPUT_SETTLE);
        }
        // The accessibility client is bound to this session's bus; drop it before the bus goes.
        self.a11y.reset();
        let kind = session.kind();
        let Stopped { kept, warnings: leftovers } = session.stop();
        warnings.extend(ended);
        warnings.extend(leftovers);
        self.reset_session_state();
        SessionStopResult { stopped: true, kind: Some(kind), kept, released, warnings }
    }

    /// The current session (or none), its backends, launched apps and held input.
    fn session_info(&mut self) -> SessionInfoResult {
        let mut warnings = self.revalidate();
        self.death_after_revalidation();
        let Ok(session) = self.describe_session() else {
            return SessionInfoResult { ended: self.death(), ..Default::default() };
        };
        if session.kind == SessionKind::Live
            && self.eis_lost
            && self.compositor_is_gone(FAILED_ANSWER)
        {
            warnings.push(LIVE_GONE_TEXT.to_owned());
        }
        let apps = self.session.as_mut().map(Session::apps).unwrap_or_default();
        let held = self.held();
        SessionInfoResult { session: Some(session), apps, held, warnings, ended: None }
    }

    /// [`Self::death`], and thorough about it if KWin has closed the input connection.
    fn death_after_revalidation(&mut self) -> Option<String> {
        if self.eis_lost { self.find_death() } else { self.death() }
    }

    // -- Apps ----------------------------------------------------------------

    /// Launch a program in the session (shell-style split, no shell); output goes to a log.
    fn app_launch(&mut self, params: AppLaunchParams) -> Result<AppLaunchResult> {
        let AppLaunchParams { command, env } = params;
        let env = env.unwrap_or_default();
        let argv = split_command(&command)?;
        check_env(&env)?;
        let launched = self.require_session()?.launch_app(&argv, &env);
        let app = launched.map_err(|error| match error {
            Error::Runtime(why) if self.find_death().is_some() => {
                Error::Runtime(format!("Failed to launch {}: {why}", quoted(&command)))
            }
            Error::Runtime(why) => Error::Runtime(format!(
                "Failed to launch {}: {why}\n\
                 The session is still running; call session_stop to roll back.",
                quoted(&command)
            )),
            other => other,
        })?;
        Ok(AppLaunchResult {
            pid: app.pid,
            command,
            log_path: path_text(&app.log_path),
            log_uri: format!("kwin://apps/{}/log", app.pid),
        })
    }

    /// The tail of the captured stdout/stderr of a launched app (0 = whole log).
    fn app_log(&mut self, params: AppLogParams) -> Result<AppLogResult> {
        let AppLogParams { pid, last_n_lines } = params;
        if last_n_lines < 0 {
            return Err(Error::Invalid(format!(
                "last_n_lines must be 0 (all) or a positive integer, got {last_n_lines}"
            )));
        }
        self.require_session()?.read_app_log(pid, last_n_lines)
    }

    // -- Screen and elements -------------------------------------------------

    /// Capture the workspace, a rectangle of it, or one window, with its coordinate mapping.
    fn screen_capture(&mut self, params: ScreenCaptureParams) -> Result<ScreenCaptureResult> {
        let ScreenCaptureParams { window, region, max_edge, include_cursor } = params;
        let max_edge = max_edge.unwrap_or(self.screenshot_max_edge);
        if max_edge < 0 {
            return Err(Error::Invalid(format!("max_edge must be 0 or positive, got {max_edge}")));
        }
        let window_id = match &window {
            None => None,
            Some(_) if region.is_some() => {
                return Err(Error::invalid("Pass either window or region, not both."));
            }
            Some(window) => {
                check_selector(window)?;
                Some(select_one(list_windows(&self.kwin()?)?, window)?.id)
            }
        };
        let info = self.require_session()?.info();
        let (path, captured, warning) = match &window_id {
            Some(id) => capture_window(info, include_cursor, id)?,
            None => {
                let (path, captured) = capture_screenshot(info, include_cursor)?;
                (path, captured, None)
            }
        };
        let mapping = reframe(&path, &captured, region, max_edge).inspect_err(|_| {
            // The caller gets no path for this capture, so do not leave it behind.
            let _ = fs::remove_file(&path);
        })?;
        let frame = to_frame(&path, &mapping, None)?;
        Ok(ScreenCaptureResult { frame, window_id, warnings: warning.into_iter().collect() })
    }

    /// AT-SPI2 elements matching the locator, in pre-order; with `wait`, poll first.
    fn element_query(&mut self, params: ElementQueryParams) -> Result<ElementList> {
        let ElementQueryParams { locator, max_depth, wait } = params;
        let env = self.require_session()?.env();
        let max_depth = max_depth.unwrap_or_else(|| locator.default_max_depth());
        let (reading, wait) = match wait {
            None => (self.a11y.query(&env, &locator, max_depth)?, None),
            Some(Wait { until, timeout_ms, poll_interval_ms }) => {
                let (reading, satisfied, elapsed_ms) = self.a11y.wait(
                    &env,
                    &locator,
                    max_depth,
                    until,
                    timeout_ms,
                    poll_interval_ms,
                )?;
                (reading, Some(ElementWaitResult { until, timeout_ms, satisfied, elapsed_ms }))
            }
        };
        let Reading { elements, warnings, unanswered, depth_limit } = reading;
        Ok(ElementList { locator, elements, wait, warnings, unanswered, depth_limit })
    }

    /// Invoke a named AT-SPI action on exactly one element.
    ///
    /// Refusals are errors. A matched action whose dispatch the application did not confirm
    /// is reported as sent, since it may have run.
    fn element_act(&mut self, params: ElementActParams) -> Result<ElementActResult> {
        let ElementActParams { element, action, capture } = params;
        let actions = action_names(&action)?;
        if let ElementAddress::Strict(address) = &element
            && !address.strict.names_elements()
        {
            return Err(Error::invalid(
                "element_act needs a locator that names the element.\n\
                 Add query, role or states to strict, or pass a ref from element_query.",
            ));
        }
        let env = self.require_session()?.env();
        if let ElementAddress::Ref(address) = &element {
            self.a11y.check_ref(&address.r#ref)?;
        }
        let invoked = self.a11y.invoke(&env, &element, &actions)?;
        let base = self.input_epilogue("element_act", None, None, Vec::new(), capture.as_ref());
        Ok(ElementActResult {
            base: ActionBase { element: Some(invoked.element), ..base },
            action: invoked.action,
            dispatch: match invoked.error {
                Some(_) => Dispatch::SentUnconfirmed,
                None => Dispatch::Confirmed,
            },
            dispatch_error: invoked.error,
        })
    }

    // -- Windows and desktops ------------------------------------------------

    fn window_list(&mut self, filter: Option<WindowSelector>) -> Result<WindowList> {
        let windows = select_windows(list_windows(&self.kwin()?)?, filter.as_ref())?;
        Ok(WindowList { filter, windows })
    }

    fn desktop_list(&mut self) -> Result<DesktopList> {
        let reply = self
            .kwin()?
            .desktops(None)
            .map_err(|error| Error::Runtime(format!("Virtual desktops unavailable: {error}")))?;
        Ok(DesktopList { desktops: reply.desktops, current_desktop_id: Some(reply.current) })
    }

    /// Raise and activate exactly one window, then read it back.
    fn window_focus(&mut self, params: WindowFocusParams) -> Result<WindowFocusResult> {
        let WindowFocusParams { window, capture } = params;
        check_selector(&window)?;
        let kwin = self.kwin()?;
        let window_id = select_one(list_windows(&kwin)?, &window)?.id;
        kwin.activate(&window_id).map_err(|error| {
            Error::Runtime(format!("Failed to focus {}: {error}", quoted(&window_id)))
        })?;
        let (window, observation_error) = observe_window(&kwin, &window_id);
        let mut warnings = Vec::new();
        let frames = self.capture(capture.as_ref(), &mut warnings);
        Ok(WindowFocusResult { window_id, window, observation_error, frames, warnings })
    }

    /// Set the frame and/or virtual desktop of exactly one window, then read it back.
    ///
    /// A desktop move KWin would carry over to related windows is refused before anything is
    /// assigned. The readback is post-action compositor state, not proof that every requested
    /// field was applied.
    fn window_place(&mut self, params: WindowPlaceParams) -> Result<WindowPlaceResult> {
        let WindowPlaceParams { window, frame, desktop, capture } = params;
        let requested = requested_fields(frame.as_ref(), desktop.as_deref())?;
        check_selector(&window)?;
        let kwin = self.kwin()?;
        let target = select_one(list_windows(&kwin)?, &window)?;
        let window_id = target.id;
        let mut before = PlaceBefore {
            app_id: target.app_id,
            caption: target.caption,
            frame: target.frame,
            desktops: target.desktops,
            on_all_desktops: target.on_all_desktops,
            moveable: target.moveable,
            resizeable: target.resizeable,
        };
        let mut current_desktop_before = None;
        if let Some(desktop) = &desktop {
            // Every desktop refusal must leave the window untouched, so the checks run before
            // the frame changes; the assignment itself comes last.
            set_desktop(&kwin, &window_id, desktop, true)?;
        }
        if let Some(frame) = &frame {
            // KWin does not apply frameGeometry to a window on a non-current (hidden) desktop,
            // so the frame is set before the desktop move.
            let reply = kwin
                .set_geometry(&window_id, frame.x, frame.y, frame.width, frame.height)
                .map_err(|error| {
                    let id = quoted(&window_id);
                    Error::Runtime(format!("Failed to set geometry for {id}: {error}"))
                })?;
            check_geometry_reply(&window_id, frame, &reply)?;
            if let Some(values) = reply.before {
                before.frame = rect_from(values);
            }
            before.app_id = reply.app.unwrap_or(before.app_id);
            before.caption = reply.caption.unwrap_or(before.caption);
            before.moveable = reply.moveable.unwrap_or(before.moveable);
            before.resizeable = reply.resizeable.unwrap_or(before.resizeable);
        }
        if let Some(desktop) = &desktop {
            let assigned = set_desktop(&kwin, &window_id, desktop, false)?;
            before.desktops = assigned.before.unwrap_or(before.desktops);
            before.on_all_desktops =
                assigned.before_on_all_desktops.unwrap_or(before.on_all_desktops);
            current_desktop_before = Some(assigned.current);
        }
        // KWin commits frameGeometry changes only after the client has redrawn, so the
        // post-action state is read until it matches the request. A client may also round or
        // refuse the size; then the last state read is the answer.
        let deadline = Instant::now() + PLACE_SETTLE;
        let (window, observation_error, applied, pending) = loop {
            let (window, error) = observe_window(&kwin, &window_id);
            let (applied, pending) =
                placement_outcome(&requested, desktop.as_deref(), window.as_ref(), error.is_some());
            let settled = window.is_none() || pending.is_empty();
            if settled || Instant::now() >= deadline {
                break (window, error, applied, pending);
            }
            thread::sleep(PLACE_POLL);
        };
        let current_desktop_after = desktop
            .as_ref()
            .and_then(|_| kwin.desktops(Some(&window_id)).ok())
            .map(|readback| readback.current);
        let mut warnings = Vec::new();
        let frames = self.capture(capture.as_ref(), &mut warnings);
        Ok(WindowPlaceResult {
            window_id,
            requested_frame: frame,
            requested_desktop: desktop,
            window,
            observation_error,
            before,
            applied,
            pending,
            current_desktop_before,
            current_desktop_after,
            frames,
            warnings,
        })
    }

    /// The one window the selector names, or None when an id-only selector matches nothing.
    /// Other selectors that match no window or several are errors, as for every mutator.
    pub fn close_target(&mut self, window: &WindowSelector) -> Result<Option<CloseTarget>> {
        self.find_close_target(window).map_err(|error| self.explain(error))
    }

    fn find_close_target(&mut self, window: &WindowSelector) -> Result<Option<CloseTarget>> {
        check_selector(window)?;
        let windows = list_windows(&self.kwin()?)?;
        let id_only = WindowSelector { id: None, ..window.clone() }.is_empty();
        let target = match &window.id {
            Some(id) if id_only => windows.into_iter().find(|window| window.id == *id),
            _ => Some(select_one(windows, window)?),
        };
        Ok(target.map(|Window { id, app_id, caption, closeable, .. }| CloseTarget {
            window_id: id,
            app_id,
            caption,
            closeable,
        }))
    }

    /// Ask exactly one window to close (the app may refuse), honouring the consent outcome.
    ///
    /// The session kind is checked here again: a live session needs `Accepted`, so a session
    /// that turned live after the caller decided no consent was needed refuses. The window is
    /// resolved again too, so one that vanished meanwhile is reported, not closed.
    fn window_close(
        &mut self,
        window: &WindowSelector,
        capture: Option<&Capture>,
        consent: CloseConsent,
    ) -> Result<WindowCloseResult> {
        check_selector(window)?;
        self.require_session()?;
        let consent = effective_consent(self.is_live(), consent);
        let Some(target) = self.find_close_target(window)? else {
            return Ok(no_such_window(window.id.clone().unwrap_or_default()));
        };
        let refusal = if !target.closeable {
            Some(CloseRefusal::NotCloseable)
        } else if !matches!(consent, CloseConsent::NotRequired | CloseConsent::Accepted) {
            Some(CloseRefusal::NoConsent)
        } else {
            None
        };
        let mut result = WindowCloseResult {
            window_id: target.window_id,
            app_id: Some(target.app_id),
            caption: Some(target.caption),
            requested: false,
            consent: Some(consent),
            refusal,
            frames: Vec::new(),
            warnings: Vec::new(),
        };
        if refusal.is_some() {
            return Ok(result);
        }
        let reply = self.kwin()?.close(&result.window_id).map_err(|error| {
            let id = quoted(&result.window_id);
            Error::Runtime(format!("Failed to close window {id}: {error}"))
        })?;
        if !reply.found {
            return Ok(no_such_window(result.window_id));
        }
        result.app_id = reply.app.or(result.app_id);
        result.caption = reply.caption.or(result.caption);
        if reply.closeable != Some(true) {
            result.refusal = Some(CloseRefusal::NotCloseable);
            return Ok(result);
        }
        result.requested = true;
        result.frames = self.capture(capture, &mut result.warnings);
        Ok(result)
    }

    // -- Pointer -------------------------------------------------------------

    fn pointer_click(&mut self, params: PointerClickParams) -> Result<PointerClickResult> {
        let PointerClickParams { target, button, count, modifiers, hold_ms, capture } = params;
        let modifiers = modifiers.filter(|chord| !chord.is_empty());
        if !(1..=3).contains(&count) {
            return Err(Error::Invalid(format!("count must be 1, 2 or 3, got {count}.")));
        }
        let modifier_codes = modifier_keycodes(modifiers.as_deref())?;
        let mut warnings = self.input_prologue()?;
        let [(point, element)] = self.resolve_targets([&target])?;
        let input = self.require_input()?;
        let modifier_keys = input.modifier_keys(&modifier_codes)?;
        input.check_not_held("pointer_click", &[button], &modifier_keys)?;
        warnings.extend(input.moved_while_held(Some(button)));
        input.mouse_click(point.x, point.y, button, count, &modifier_keys, hold_ms)?;
        Ok(PointerClickResult {
            action: self.input_epilogue(
                "pointer_click",
                Some(point),
                element,
                warnings,
                capture.as_ref(),
            ),
            button,
            count,
            modifiers,
            hold_ms,
        })
    }

    fn pointer_move(&mut self, params: PointerMoveParams) -> Result<PointerMoveResult> {
        let PointerMoveParams { target, capture } = params;
        let warnings = self.input_prologue()?;
        let [(point, element)] = self.resolve_targets([&target])?;
        let input = self.require_input()?;
        input.check_move_allowed()?;
        input.mouse_move(point.x, point.y)?;
        Ok(PointerMoveResult {
            action: self.input_epilogue(
                "pointer_move",
                Some(point),
                element,
                warnings,
                capture.as_ref(),
            ),
        })
    }

    /// Move the pointer by a delta; no position is resolved or reported.
    fn pointer_move_relative(
        &mut self,
        params: PointerMoveRelativeParams,
    ) -> Result<PointerMoveRelativeResult> {
        let PointerMoveRelativeParams { dx, dy, capture } = params;
        let warnings = self.input_prologue()?;
        self.require_input()?.mouse_move_relative(dx, dy)?;
        Ok(PointerMoveRelativeResult {
            action: self.input_epilogue(
                "pointer_move_relative",
                None,
                None,
                warnings,
                capture.as_ref(),
            ),
            dx,
            dy,
        })
    }

    /// Move to a target and scroll the wheel (positive delta = down/right).
    fn pointer_scroll(&mut self, params: PointerScrollParams) -> Result<PointerScrollResult> {
        let PointerScrollParams { target, delta, axis, unit, steps, capture } = params;
        let steps = steps.max(1);
        let mut warnings = self.input_prologue()?;
        let [(point, element)] = self.resolve_targets([&target])?;
        let input = self.require_input()?;
        warnings.extend(input.moved_while_held(None));
        let horizontal = axis == ScrollAxis::Horizontal;
        let discrete = unit == ScrollUnit::Detent;
        input.mouse_scroll(point.x, point.y, delta, horizontal, discrete, steps)?;
        Ok(PointerScrollResult {
            action: self.input_epilogue(
                "pointer_scroll",
                Some(point),
                element,
                warnings,
                capture.as_ref(),
            ),
            delta,
            axis,
            unit,
            steps,
        })
    }

    /// Press a button at one target, move through waypoints, release at another.
    fn pointer_drag(&mut self, params: PointerDragParams) -> Result<PointerDragResult> {
        let PointerDragParams { from, to, button, modifiers, waypoints, dwell_ms, capture } =
            params;
        let modifiers = modifiers.filter(|chord| !chord.is_empty());
        let modifier_codes = modifier_keycodes(modifiers.as_deref())?;
        let waypoints: Vec<(i64, i64, i64)> =
            waypoints.unwrap_or_default().iter().map(|w| (w.x, w.y, w.dwell_ms)).collect();
        let mut warnings = self.input_prologue()?;
        let [(start, _), (end, element)] = self.resolve_targets([&from, &to])?;
        let input = self.require_input()?;
        let modifier_keys = input.modifier_keys(&modifier_codes)?;
        input.check_not_held("pointer_drag", &[button], &modifier_keys)?;
        warnings.extend(input.moved_while_held(Some(button)));
        input.mouse_drag(
            start.x,
            start.y,
            end.x,
            end.y,
            button,
            &modifier_keys,
            &waypoints,
            dwell_ms,
        )?;
        Ok(PointerDragResult {
            action: self.input_epilogue(
                "pointer_drag",
                Some(end),
                element,
                warnings,
                capture.as_ref(),
            ),
            start,
            button,
            modifiers,
            waypoints: waypoints.len() as i64,
            dwell_ms,
        })
    }

    /// Press, move or release one mouse button across calls; each phase moves to the target.
    fn pointer_hold(&mut self, params: PointerHoldParams) -> Result<PointerHoldResult> {
        let PointerHoldParams { phase, target, button, capture } = params;
        let warnings = self.input_prologue()?;
        let [(point, element)] = self.resolve_targets([&target])?;
        let input = self.require_input()?;
        let changed = match phase {
            PointerHoldPhase::Press => input.mouse_button_down(point.x, point.y, button)?,
            PointerHoldPhase::Move => {
                input.mouse_hold_move(point.x, point.y, button)?;
                false
            }
            PointerHoldPhase::Release => input.mouse_button_up(point.x, point.y, button)?,
        };
        Ok(PointerHoldResult {
            action: self.input_epilogue(
                "pointer_hold",
                Some(point),
                element,
                warnings,
                capture.as_ref(),
            ),
            phase,
            button,
            changed,
        })
    }

    // -- Keyboard ------------------------------------------------------------

    /// Press and release one key or chord, e.g. `Return` or `ctrl+shift+t`.
    fn keyboard_press(&mut self, params: KeyboardPressParams) -> Result<KeyboardPressResult> {
        let KeyboardPressParams { keys, capture } = params;
        Chord::parse(&keys)?;
        let warnings = self.input_prologue()?;
        let input = self.require_input()?;
        input.keyboard_key("keyboard_press", &keys)?;
        Ok(KeyboardPressResult {
            action: self.input_epilogue("keyboard_press", None, None, warnings, capture.as_ref()),
            keys,
        })
    }

    /// Insert text at the keyboard focus: key events on the active keyboard layout, or Unicode text.
    fn keyboard_type(&mut self, params: KeyboardTypeParams) -> Result<KeyboardTypeResult> {
        let KeyboardTypeParams { text, method, capture } = params;
        match method {
            TypeMethod::Keys => check_typeable(&text)?,
            TypeMethod::Unicode if text.contains('\0') => {
                return Err(Error::invalid("text must not contain NUL characters"));
            }
            TypeMethod::Unicode => {}
        }
        let warnings = self.input_prologue()?;
        let route = match method {
            TypeMethod::Keys => {
                let input = self.require_input()?;
                input.keyboard_type(&text)?;
                "keys".to_owned()
            }
            // Nothing to insert: the paste route would still send the chord.
            TypeMethod::Unicode if text.is_empty() => "wtype".to_owned(),
            TypeMethod::Unicode => self.type_unicode(&text)?,
        };
        Ok(KeyboardTypeResult {
            action: self.input_epilogue("keyboard_type", None, None, warnings, capture.as_ref()),
            method,
            route,
            chars: text.chars().count() as i64,
            echo: text_echo(&text),
        })
    }

    fn type_unicode(&mut self, text: &str) -> Result<String> {
        let kwin = self.kwin()?;
        let env = self.require_session()?.env();
        // The paste chord depends on the focused app: an unbound Ctrl+V in a terminal reaches
        // the pty as ^V and alters the next keystroke. A callable keeps the query off the
        // virtual-keyboard route.
        let mut focused_class = || kwin.active_class().ok();
        let mut before_paste =
            |input: &mut InputBackend, chord: &str| input.check_chord("keyboard_type", chord);
        let input = self.require_input()?;
        input
            .keyboard_type_unicode(text, &env, &mut focused_class, &mut before_paste)?
            .map(|route| route.render())
            .ok_or_else(|| Error::Runtime(format!("Failed to type unicode: {}", text_echo(text))))
    }

    /// Press or release one key or chord across calls (modifiers first on press).
    fn keyboard_hold(&mut self, params: KeyboardHoldParams) -> Result<KeyboardHoldResult> {
        let KeyboardHoldParams { phase, keys, capture } = params;
        Chord::parse(&keys)?;
        let warnings = self.input_prologue()?;
        let input = self.require_input()?;
        let changed = match phase {
            KeyboardHoldPhase::Press => input.keyboard_key_down(&keys)?,
            KeyboardHoldPhase::Release => input.keyboard_key_up(&keys)?,
        };
        Ok(KeyboardHoldResult {
            action: self.input_epilogue("keyboard_hold", None, None, warnings, capture.as_ref()),
            phase,
            keys,
            changed,
        })
    }

    // -- Touch ---------------------------------------------------------------

    /// Tap a target with one touch contact (does not move the pointer).
    fn touch_tap(&mut self, params: TouchTapParams) -> Result<TouchTapResult> {
        let TouchTapParams { target, hold_ms, capture } = params;
        let warnings = self.input_prologue()?;
        let [(point, element)] = self.resolve_targets([&target])?;
        self.require_input()?.touch_tap(point.x, point.y, hold_ms)?;
        Ok(TouchTapResult {
            action: self.input_epilogue(
                "touch_tap",
                Some(point),
                element,
                warnings,
                capture.as_ref(),
            ),
            hold_ms,
        })
    }

    /// Swipe with N parallel contacts from one target to another.
    fn touch_swipe(&mut self, params: TouchSwipeParams) -> Result<TouchSwipeResult> {
        let TouchSwipeParams { from, to, fingers, duration_ms, capture } = params;
        if fingers < 1 {
            return Err(Error::Invalid(format!(
                "touch_swipe fingers must be at least 1, got {fingers}"
            )));
        }
        if fingers > MAX_FINGERS {
            return Err(Error::Invalid(format!(
                "touch_swipe fingers must be at most {MAX_FINGERS}, got {fingers}"
            )));
        }
        let warnings = self.input_prologue()?;
        let [(start, _), (end, element)] = self.resolve_targets([&from, &to])?;
        let input = self.require_input()?;
        if fingers == 1 {
            input.touch_swipe(start.x, start.y, end.x, end.y, duration_ms)?;
        } else {
            input.touch_multi_swipe(start.x, start.y, end.x, end.y, fingers, duration_ms)?;
        }
        Ok(TouchSwipeResult {
            action: self.input_epilogue(
                "touch_swipe",
                Some(end),
                element,
                warnings,
                capture.as_ref(),
            ),
            start,
            fingers,
            duration_ms,
        })
    }

    /// Move two contacts symmetrically toward or away from a centre.
    fn touch_pinch(&mut self, params: TouchPinchParams) -> Result<TouchPinchResult> {
        let TouchPinchParams { center, start_distance, end_distance, duration_ms, capture } =
            params;
        let warnings = self.input_prologue()?;
        let [(point, element)] = self.resolve_targets([&center])?;
        self.require_input()?.touch_pinch(
            point.x,
            point.y,
            start_distance,
            end_distance,
            duration_ms,
        )?;
        Ok(TouchPinchResult {
            action: self.input_epilogue(
                "touch_pinch",
                Some(point),
                element,
                warnings,
                capture.as_ref(),
            ),
            start_distance,
            end_distance,
            duration_ms,
        })
    }

    // -- Clipboard -----------------------------------------------------------

    fn clipboard_read(&mut self) -> Result<ClipboardText> {
        let env = self.require_clipboard()?;
        Ok(ClipboardText { text: clipboard::read_text(&env)? })
    }

    fn clipboard_write(&mut self, params: ClipboardWriteParams) -> Result<ClipboardWriteResult> {
        let ClipboardWriteParams { text } = params;
        let env = self.require_clipboard()?;
        clipboard::write_text(&env, &text)?;
        Ok(ClipboardWriteResult { length: text.chars().count() as i64, echo: text_echo(&text) })
    }

    // -- Escape hatches ------------------------------------------------------

    fn dbus_call(&mut self, params: DbusCallParams) -> Result<DbusReply> {
        let DbusCallParams { service, path, interface, method, args } = params;
        let address = &self.require_session()?.info().dbus_address;
        dbus_call::call(address, &service, &path, &interface, &method, &args.unwrap_or_default())
    }

    fn wayland_list(&mut self, params: WaylandListParams) -> Result<WaylandGlobals> {
        let env = self.require_session()?.env();
        wayland_globals::list(&env, &params.filter)
    }
}

// -- Arguments ---------------------------------------------------------------

fn check_session_start(params: &SessionStartParams) -> Result<()> {
    for (name, value) in [
        ("screen_width", params.screen_width),
        ("screen_height", params.screen_height),
        ("output_count", params.output_count),
    ] {
        if value <= 0 {
            return Err(Error::Invalid(format!("{name} must be a positive integer, got {value}")));
        }
    }
    if params.retention.home && params.home == HomeMode::Host {
        return Err(Error::invalid(
            "retention.home=true needs home='isolated'.\n\
             Pass home='isolated', or drop retention.home.",
        ));
    }
    Ok(())
}

/// Split the `command` of app_launch into words, refusing empty and malformed ones.
fn split_command(text: &str) -> Result<Vec<String>> {
    let invalid = |why: &str| Error::Invalid(format!("Invalid command: {why}"));
    if text.contains('\0') {
        return Err(invalid("it contains a NUL byte"));
    }
    let argv = split_words(text).map_err(invalid)?;
    if argv.is_empty() {
        return Err(Error::invalid("command must contain a command to launch"));
    }
    Ok(argv)
}

/// Refuse environment entries that execve cannot pass on, before anything spawns.
fn check_env(env: &BTreeMap<String, String>) -> Result<()> {
    for (name, value) in env {
        if name.is_empty() || name.contains(['=', '\0']) {
            return Err(Error::Invalid(format!(
                "Invalid env name {}: it must be non-empty, without '=' or a NUL byte",
                quoted(name)
            )));
        }
        if value.contains('\0') {
            return Err(Error::Invalid(format!(
                "Invalid env value for {name}: it contains a NUL byte"
            )));
        }
    }
    Ok(())
}

/// Refuse an empty or `kind=[]` selector before any session lookup, with the teaching error
/// `select_one` raises for it.
fn check_selector(window: &WindowSelector) -> Result<()> {
    if window.is_empty() || window.kind.as_ref().is_some_and(Vec::is_empty) {
        select_one(Vec::new(), window)?;
    }
    Ok(())
}

/// The `|`-separated action names, trimmed and without case-insensitive duplicates.
fn action_names(action: &str) -> Result<Vec<String>> {
    if action.trim().is_empty() {
        return Err(Error::invalid("element_act needs an action name, e.g. \"Press\"."));
    }
    let mut names: Vec<String> = Vec::new();
    for name in action.split('|').map(str::trim) {
        if name.is_empty() {
            return Err(Error::invalid("element_act action names must be non-blank strings."));
        }
        if !names.iter().any(|seen| seen.to_lowercase() == name.to_lowercase()) {
            names.push(name.to_owned());
        }
    }
    Ok(names)
}

/// The frame fields `window_place` was asked to set, by name.
fn requested_fields(
    frame: Option<&PartialRect>,
    desktop: Option<&str>,
) -> Result<Vec<(&'static str, i64)>> {
    if frame.is_none() && desktop.is_none() {
        return Err(Error::invalid(
            "window_place needs at least one of frame/desktop.\n\
             Pass frame={x, y, width, height} and/or desktop=<id from desktop_list>.",
        ));
    }
    let Some(frame) = frame else { return Ok(Vec::new()) };
    let mut requested = Vec::new();
    for (field, value) in
        [("x", frame.x), ("y", frame.y), ("width", frame.width), ("height", frame.height)]
    {
        let Some(value) = value else { continue };
        // KWin geometry is a QRectF; the signed 32-bit range keeps the value exact on its way
        // through JSON and the script's JS numbers.
        if i32::try_from(value).is_err() {
            return Err(Error::Invalid(format!(
                "window_place frame.{field} must be within the signed 32-bit range, got {value}."
            )));
        }
        requested.push((field, value));
    }
    Ok(requested)
}

// -- Targets -----------------------------------------------------------------

/// The global point `target` names, given the live state of the elements it may refer to.
fn aim(target: &Target, elements: &[UIElement]) -> Result<(Point, Option<UIElement>)> {
    let target = match target {
        Target::Point(point) => return Ok((*point, None)),
        Target::Element(target) => target,
    };
    let Some(element) = elements.iter().find(|element| element.r#ref == target.r#ref) else {
        return Err(Error::Runtime(format!(
            "Stale ref {} (element no longer exists); re-run element_query.",
            target.r#ref
        )));
    };
    let Some(rect) = element.rect else {
        return Err(Error::Runtime(format!(
            "Element {} has no screen position (unavailable: {}).\n\
             Use element_act(element={{ref}}, action) or pick another element.",
            target.r#ref,
            element.unavailable.as_deref().unwrap_or("unknown")
        )));
    };
    let offset = |name: &str, centre: i64, offset: i64| {
        centre.checked_add(offset).ok_or_else(|| {
            Error::Invalid(format!("{name}={offset} puts the target out of the integer range."))
        })
    };
    let point = Point {
        x: offset("dx", rect.x + rect.width / 2, target.dx)?,
        y: offset("dy", rect.y + rect.height / 2, target.dy)?,
    };
    Ok((point, Some(element.clone())))
}

// -- Sessions ----------------------------------------------------------------

/// `value`, or the environment variable `name` when it is empty.
fn or_env(value: String, name: &str) -> Option<String> {
    if value.is_empty() {
        env::var(name).ok().filter(|value| !value.is_empty())
    } else {
        Some(value)
    }
}

/// Check that a compositor listens on the Wayland display; the error says why not.
fn check_wayland_display(display: &str) -> Result<(), String> {
    let mut path = PathBuf::from(display);
    if !path.is_absolute() {
        let runtime_dir = env::var_os("XDG_RUNTIME_DIR")
            .filter(|dir| !dir.is_empty())
            .ok_or("XDG_RUNTIME_DIR is not set")?;
        path = Path::new(&runtime_dir).join(path);
    }
    let shown = path.display();
    let metadata =
        fs::metadata(&path).map_err(|error| format!("{error}: {}", quoted(&path_text(&path))))?;
    if !metadata.file_type().is_socket() {
        return Err(format!("{shown} is not a Unix socket"));
    }
    clipboard::connect_at_once(&path).map(drop).map_err(|error| error.to_string())
}

/// Apply `enable` and read the desktop's accessibility switch.
fn live_accessibility(
    session: &mut Session,
    dbus_address: &str,
    enable: bool,
    warnings: &mut Vec<String>,
) -> AccessibilityState {
    let state = if enable {
        session.enable_accessibility().map(|switched| {
            if switched {
                warnings.push(
                    "switched on for this connection; an app that reads it only at startup \
                     must be restarted"
                        .to_owned(),
                );
                AccessibilityState::SwitchedOn
            } else {
                AccessibilityState::On
            }
        })
    } else {
        accessibility_enabled(dbus_address).map(|enabled| {
            if enabled {
                AccessibilityState::On
            } else {
                warnings.push("Reconnect with enable_accessibility=true".to_owned());
                AccessibilityState::Off
            }
        })
    };
    state.unwrap_or_else(|error| {
        warnings.push(format!("org.a11y.Status unavailable ({error})"));
        AccessibilityState::Unavailable
    })
}

/// The KWin workspace union, with the same meaning for virtual and live sessions.
fn workspace_screen_size(dbus_address: &str, warnings: &mut Vec<String>) -> Option<ScreenSize> {
    match KWin::new(dbus_address).outputs() {
        Ok(outputs) => outputs.virtual_rect.map(|[_, _, width, height]| ScreenSize {
            width: width.round_ties_even() as i64,
            height: height.round_ties_even() as i64,
        }),
        Err(error) => {
            warnings.push(format!("workspace size unavailable ({error})"));
            None
        }
    }
}

fn path_text(path: &Path) -> String {
    path.to_string_lossy().into_owned()
}

// -- Windows -----------------------------------------------------------------

/// Every KWin window, in KWin's order.
fn list_windows(kwin: &KWin) -> Result<Vec<Window>> {
    let windows = kwin
        .windows()
        .map_err(|error| Error::Runtime(format!("Window list unavailable: {error}")))?;
    Ok(windows.iter().map(window_from_kwin).collect())
}

/// Read one window back after a request: (window or None if gone, error).
fn observe_window(kwin: &KWin, window_id: &str) -> (Option<Window>, Option<String>) {
    match kwin.windows() {
        Ok(windows) => {
            let window = windows.iter().find(|window| window.id == window_id);
            (window.map(window_from_kwin), None)
        }
        Err(error) => (None, Some(error.to_string())),
    }
}

/// KWin may report fractional geometry and zero sizes.
fn rect_from(values: [f64; 4]) -> Rect {
    let [x, y, width, height] = values.map(|value| value.round_ties_even() as i64);
    Rect { x, y, width: width.max(1), height: height.max(1) }
}

/// Put one window on exactly one desktop; refusals are errors. `check_only` runs the same
/// checks, with the same refusals, without assigning anything.
fn set_desktop(
    kwin: &KWin,
    window_id: &str,
    desktop_id: &str,
    check_only: bool,
) -> Result<SetDesktopReply> {
    let id = quoted(window_id);
    let reply = kwin.set_desktop(window_id, desktop_id, check_only).map_err(|error| {
        Error::Runtime(if check_only {
            format!("Failed to check the desktop move of {id}: {error}; nothing was changed.")
        } else {
            // The script may have assigned the window before its reply was lost.
            format!(
                "Failed to confirm the desktop of {id}: {error}. The window may already have moved."
            )
        })
    })?;
    let known_desktops = || {
        let known = kwin.desktops(None).ok()?;
        Some(known.desktops.into_iter().map(|desktop| desktop.id).collect())
    };
    check_desktop_reply(window_id, desktop_id, &reply, known_desktops)?;
    Ok(reply)
}

/// The script assigns nothing unless both the window and the desktop exist and no other
/// window would move along.
fn check_desktop_reply(
    window_id: &str,
    desktop_id: &str,
    reply: &SetDesktopReply,
    known_desktops: impl FnOnce() -> Option<Vec<String>>,
) -> Result<()> {
    let id = quoted(window_id);
    let problem = if !reply.window_found {
        format!("No window with id {id}.")
    } else if !reply.desktop_found {
        let remedy = match known_desktops() {
            Some(ids) => {
                let ids: Vec<String> = ids.iter().map(|id| quoted(id)).collect();
                format!("Use an id from desktop_list: {}.", ids.join(", "))
            }
            None => "Use an id from desktop_list.".to_owned(),
        };
        format!(
            "No virtual desktop with id {} (unknown desktop id); nothing was changed.\n{remedy}",
            quoted(desktop_id)
        )
    } else {
        match reply.refused {
            None => return Ok(()),
            Some(DesktopRefusal::Unsupported) => format!(
                "Refused: a window with an unresolvable transient relationship \
                 (X11 group transient) exists, so KWin could move windows besides {id}; \
                 nothing was changed."
            ),
            Some(DesktopRefusal::Related) => {
                let related = reply.related.as_deref().unwrap_or_default();
                let listed: Vec<String> = related
                    .iter()
                    .map(|window| {
                        let (app, caption) = (bare_field(&window.app), quoted(&window.caption));
                        format!("{} {app} {caption}", window.id)
                    })
                    .collect();
                format!(
                    "Refused: KWin would also move {} related window(s) of {id} \
                     (transient or modal relationships): {}; nothing was changed.",
                    related.len(),
                    listed.join("; ")
                )
            }
        }
    };
    Err(Error::Runtime(problem))
}

/// The script refuses sizes beyond the live workspace without assigning anything, so there is
/// no post-action state to observe then.
fn check_geometry_reply(window_id: &str, frame: &PartialRect, reply: &GeometryReply) -> Result<()> {
    if !reply.found {
        return Err(Error::Runtime(format!("No window with id {}.", quoted(window_id))));
    }
    let Some(rejected) = &reply.rejected else { return Ok(()) };
    let oversized = if rejected == "width" { frame.width } else { frame.height };
    Err(Error::Invalid(format!(
        "window_place frame.{rejected} must be at most {} (the KWin workspace {rejected}; \
         start the session with a larger screen for bigger windows), got {}.",
        reply.limit.unwrap_or_default(),
        oversized.unwrap_or_default()
    )))
}

/// Which requested parts the observed window shows, and the frame fields it does not.
///
/// A window that is gone has nothing pending; one that could not be read has everything.
fn placement_outcome(
    requested: &[(&'static str, i64)],
    desktop: Option<&str>,
    observed: Option<&Window>,
    observation_failed: bool,
) -> (PlaceApplied, Vec<String>) {
    let pending: Vec<String> = requested
        .iter()
        .filter(|(field, value)| match observed {
            Some(Window { frame, .. }) => {
                let actual = match *field {
                    "x" => frame.x,
                    "y" => frame.y,
                    "width" => frame.width,
                    _ => frame.height,
                };
                actual != *value
            }
            None => observation_failed,
        })
        .map(|(field, _)| (*field).to_owned())
        .collect();
    let applied = PlaceApplied {
        frame: (!requested.is_empty()).then(|| observed.is_some() && pending.is_empty()),
        desktop: desktop.map(|desktop| {
            observed.is_some_and(|window| window.desktops == [desktop] && !window.on_all_desktops)
        }),
    };
    (applied, pending)
}

/// A live session closes only what the user accepted: closing can discard unsaved work on the
/// real desktop.
fn effective_consent(live: bool, consent: CloseConsent) -> CloseConsent {
    match consent {
        CloseConsent::NotRequired if live => CloseConsent::Unsupported,
        other => other,
    }
}

/// Nothing was asked or attempted, so consent is null.
fn no_such_window(window_id: String) -> WindowCloseResult {
    WindowCloseResult {
        window_id,
        app_id: None,
        caption: None,
        requested: false,
        consent: None,
        refusal: Some(CloseRefusal::NoWindow),
        frames: Vec::new(),
        warnings: Vec::new(),
    }
}

#[cfg(test)]
mod tests {
    use std::process::{Command, Stdio};

    use serde_json::json;

    use super::*;
    use crate::eis::Role;
    use crate::input::tests::{Event, FakeClient, setup as input_setup};
    use crate::kwin::RelatedWindow;
    use crate::kwin::fake::{Answer, FakeKWin, record};
    use crate::models::{AppEntry, ElementPoint, ImageMapping, WindowKind};
    use crate::schema::parse_call;
    use crate::screenshot::fake::{FakeScreen, Shot};
    use crate::session::tests::Harness;
    use crate::topology::{OutputGeometry, WorkspaceTopology};

    const WINDOW_ID: &str = "{k1}";
    const D1: &str = "11111111-1111-1111-1111-111111111111";
    const D2: &str = "22222222-2222-2222-2222-222222222222";

    fn invalid<T>(result: Result<T>) -> String {
        match result {
            Err(Error::Invalid(message)) => message,
            Err(other) => panic!("expected an argument error, got {other:?}"),
            Ok(_) => panic!("expected an argument error"),
        }
    }

    fn runtime<T>(result: Result<T>) -> String {
        match result {
            Err(Error::Runtime(message)) => message,
            Err(other) => panic!("expected a runtime error, got {other:?}"),
            Ok(_) => panic!("expected a runtime error"),
        }
    }

    fn execute(tool: &str, arguments: serde_json::Value) -> Result<ToolResult> {
        Engine::new(0).unwrap().call(tool, arguments)
    }

    // -- Targets --

    fn element(name: &str, rect: Option<Rect>, unavailable: Option<&str>) -> UIElement {
        UIElement {
            r#ref: name.to_owned(),
            role: "push button".to_owned(),
            name: "OK".to_owned(),
            description: String::new(),
            states: Vec::new(),
            depth: 3,
            app: "kcalc".to_owned(),
            window_id: Some(WINDOW_ID.to_owned()),
            child_count: 0,
            rect,
            unavailable: unavailable.map(str::to_owned),
            actions: vec!["Press".to_owned()],
            text: String::new(),
            value: None,
            value_max: None,
        }
    }

    fn at_element(name: &str, dx: i64, dy: i64) -> Target {
        Target::Element(ElementPoint { r#ref: name.to_owned(), dx, dy })
    }

    #[test]
    fn a_point_passes_through() {
        let point = Point { x: 7, y: 9 };
        assert_eq!(aim(&Target::Point(point), &[]), Ok((point, None)));
    }

    #[test]
    fn an_element_is_aimed_at_its_centre_plus_offset() {
        let rect = Rect { x: 100, y: 200, width: 41, height: 21 };
        let elements = [
            element("e3.1", Some(Rect { x: 0, y: 0, width: 1, height: 1 }), None),
            element("e3.17", Some(rect), None),
        ];
        let (point, found) = aim(&at_element("e3.17", 5, -3), &elements).unwrap();
        assert_eq!(point, Point { x: 125, y: 207 });
        assert_eq!(found.unwrap().r#ref, "e3.17");
    }

    #[test]
    fn an_offset_beyond_the_integer_range_is_refused() {
        let elements =
            [element("e3.1", Some(Rect { x: -100, y: 200, width: 41, height: 21 }), None)];
        for (dx, dy, name) in [(i64::MIN, 0, "dx"), (0, i64::MAX, "dy")] {
            assert_eq!(
                invalid(aim(&at_element("e3.1", dx, dy), &elements)),
                format!("{name}={} puts the target out of the integer range.", dx + dy)
            );
        }
        assert!(aim(&at_element("e3.1", i64::MAX, i64::MIN), &elements).is_ok());
    }

    #[test]
    fn an_element_without_a_position_is_an_error_that_says_why() {
        for reason in ["offscreen", "not-showing", "not-visible", "desktop-unavailable"] {
            let elements = [element("e3.4", None, Some(reason))];
            assert_eq!(
                runtime(aim(&at_element("e3.4", 0, 0), &elements)),
                format!(
                    "Element e3.4 has no screen position (unavailable: {reason}).\n\
                     Use element_act(element={{ref}}, action) or pick another element."
                )
            );
        }
        let elements = [element("e3.4", None, Some("offscreen"))];
        assert_eq!(
            runtime(aim(&at_element("e3.9", 0, 0), &elements)),
            "Stale ref e3.9 (element no longer exists); re-run element_query."
        );
    }

    #[test]
    fn unusable_refs_are_refused_before_anything_is_read() {
        // Reading an element needs a session, and there is none.
        let mut engine = Engine::new(0).unwrap();
        let point = Point { x: 7, y: 9 };
        let resolved = engine.resolve_targets([&Target::Point(point)]);
        assert_eq!(resolved, Ok([(point, None)]));

        for reference in ["", "e3", "3.1", "e3.x", "E3.1", "e3.1.2", "x e3.1"] {
            assert_eq!(
                invalid(engine.resolve_targets([&at_element(reference, 0, 0)])),
                format!(
                    "Malformed ref \"{reference}\": refs look like e<generation>.<n>, as \
                     element_query returns them.\nRe-run element_query and copy a ref."
                )
            );
        }
        let targets = [&Target::Point(point), &at_element("e2.5", 0, 0)];
        assert_eq!(
            runtime(engine.resolve_targets(targets)),
            "Stale ref e2.5 (accessibility connection restarted); re-run element_query."
        );
    }

    #[test]
    fn action_lists_are_trimmed_and_deduplicated() {
        assert_eq!(action_names(" Press |press|Click").unwrap(), ["Press", "Click"]);
        assert_eq!(
            invalid(action_names("  ")),
            "element_act needs an action name, e.g. \"Press\"."
        );
        assert_eq!(
            invalid(action_names("Press||Click")),
            "element_act action names must be non-blank strings."
        );
    }

    // -- Session and app arguments --

    #[test]
    fn session_start_checks_its_arguments_first() {
        let valid = SessionStartParams {
            screen_width: 1920,
            screen_height: 1080,
            enable_clipboard: false,
            home: HomeMode::Host,
            retention: Retention::default(),
            output_count: 1,
            enable_xwayland: false,
        };
        assert_eq!(check_session_start(&valid), Ok(()));
        for (params, expected) in [
            (SessionStartParams { screen_width: 0, ..valid.clone() }, "screen_width"),
            (SessionStartParams { screen_height: -5, ..valid.clone() }, "screen_height"),
            (SessionStartParams { output_count: 0, ..valid.clone() }, "output_count"),
        ] {
            let message = invalid(Engine::new(0).unwrap().session_start(params));
            assert!(
                message.starts_with(&format!("{expected} must be a positive integer, got ")),
                "{message}"
            );
        }
        let retained = Retention { home: true, ..Retention::default() };
        assert_eq!(
            invalid(check_session_start(&SessionStartParams { retention: retained, ..valid })),
            "retention.home=true needs home='isolated'.\n\
             Pass home='isolated', or drop retention.home."
        );
    }

    #[test]
    fn app_launch_checks_its_arguments_before_the_session() {
        for (command, expected) in [
            ("", "command must contain a command to launch"),
            ("\t\n", "command must contain a command to launch"),
            ("kcalc 'unterminated", "Invalid command: a quote is not closed"),
            ("kcalc \\", "Invalid command: a backslash ends it"),
            ("kcalc\0x", "Invalid command: it contains a NUL byte"),
        ] {
            assert_eq!(invalid(execute("app_launch", json!({"command": command}))), expected);
        }
        for (env, expected) in [
            (
                json!({"A=B": "1"}),
                "Invalid env name \"A=B\": it must be non-empty, without '=' or a NUL byte",
            ),
            (
                json!({"": "1"}),
                "Invalid env name \"\": it must be non-empty, without '=' or a NUL byte",
            ),
            (
                json!({"A\0B": "1"}),
                "Invalid env name \"A\\u0000B\": it must be non-empty, without '=' or a NUL byte",
            ),
            (json!({"A": "x\0y"}), "Invalid env value for A: it contains a NUL byte"),
        ] {
            let result = execute("app_launch", json!({"command": "kcalc", "env": env}));
            assert_eq!(invalid(result), expected);
        }
        assert_eq!(runtime(execute("app_launch", json!({"command": "kcalc"}))), NO_SESSION_TEXT);
    }

    /// An engine in a virtual session. The harness has to outlive it.
    fn in_virtual_session(harness: &Harness) -> Engine {
        Engine { session: Some(harness.session()), ..Engine::new(0).unwrap() }
    }

    fn launch(engine: &mut Engine, command: &str, env: &[(&str, &str)]) -> Result<AppLaunchResult> {
        let env: BTreeMap<_, _> = env.iter().copied().collect();
        match engine.call("app_launch", json!({"command": command, "env": env}))? {
            ToolResult::AppLaunchResult(app) => Ok(app),
            other => panic!("not a launch: {other:?}"),
        }
    }

    /// The whole log of an app, once `done` accepts the app and its lines.
    fn log_when(
        engine: &mut Engine,
        pid: i64,
        done: impl Fn(&AppEntry, &[String]) -> bool,
    ) -> Vec<String> {
        let deadline = Instant::now() + Duration::from_secs(60);
        loop {
            let entry = engine.session_info().apps.into_iter().find(|app| app.pid == pid).unwrap();
            let log = engine.app_log(AppLogParams { pid, last_n_lines: 0 }).unwrap();
            if done(&entry, &log.lines) {
                return log.lines;
            }
            assert!(Instant::now() < deadline, "{entry:?} printed {:?}", log.lines);
            thread::sleep(Duration::from_millis(20));
        }
    }

    /// Everything that `command` prints until it ends.
    fn output(engine: &mut Engine, command: &str, env: &[(&str, &str)]) -> Vec<String> {
        let pid = launch(engine, command, env).unwrap().pid;
        log_when(engine, pid, |app, _| !app.running)
    }

    const DISPLAY: &str = ":4242";

    /// Whether this process has the display and the input of a server, which apps must not get.
    /// If not, `test` runs in one that has.
    fn in_server_process(test: &str) -> bool {
        const SERVER: &str = "AGENT_KWIN_TEST_SERVER";
        if std::env::var_os(SERVER).is_some() {
            return true;
        }
        let output = Command::new(std::env::current_exe().unwrap())
            .args(["--exact", &format!("engine::tests::{test}")])
            .envs([(SERVER, "1"), ("DISPLAY", DISPLAY)])
            .stdin(Stdio::piped())
            .output()
            .unwrap();
        let stdout = String::from_utf8_lossy(&output.stdout);
        assert!(output.status.success() && stdout.contains("1 passed"), "{stdout}");
        false
    }

    #[test]
    fn an_app_has_a_log_a_group_and_no_input() {
        if !in_server_process("an_app_has_a_log_a_group_and_no_input") {
            return;
        }
        let harness = Harness::new();
        let mut engine = in_virtual_session(&harness);
        let command = "sh -c 'read x; echo rc=$?; echo err >&2; exec sleep 60'";
        let app = launch(&mut engine, command, &[]).unwrap();
        assert_eq!(app.command, command);
        assert_eq!(app.log_uri, format!("kwin://apps/{}/log", app.pid));
        let lines = log_when(&mut engine, app.pid, |app, lines| app.running && lines.len() == 2);
        assert_eq!(lines, ["rc=1", "err"]);
        assert_eq!(fs::read_to_string(&app.log_path).unwrap(), "rc=1\nerr\n");
        let artifacts_dir = engine.session_info().session.unwrap().artifacts_dir;
        assert_eq!(Path::new(&app.log_path).parent(), Some(Path::new(&artifacts_dir)));
        let pid = rustix::process::Pid::from_raw(app.pid.try_into().unwrap());
        assert_eq!(rustix::process::getpgid(pid).ok(), pid);
        let stdin = fs::read_link(format!("/proc/{}/fd/0", app.pid)).unwrap();
        assert_eq!(stdin, Path::new("/dev/null"));
        engine.session_stop();
    }

    #[test]
    fn env_reaches_one_app_and_a_display_only_apps_on_a_desktop() {
        if !in_server_process("env_reaches_one_app_and_a_display_only_apps_on_a_desktop") {
            return;
        }
        let environment = |engine: &mut Engine, env: &[(&str, &str)]| -> BTreeMap<String, String> {
            // NUL ends an entry: a value may have several lines.
            let text = output(engine, "env -0", env).join("\n");
            let entries = text.split('\0').filter_map(|entry| entry.split_once('='));
            entries.map(|(name, value)| (name.to_owned(), value.to_owned())).collect()
        };

        let harness = Harness::new();
        let mut engine = in_virtual_session(&harness);
        let info = engine.session_info().session.unwrap();
        let env = [("DISPLAY", ":9"), ("WAYLAND_DISPLAY", "wayland-other"), ("FOO", "bar")];
        let bus = "DBUS_SESSION_BUS_ADDRESS";
        let first = environment(&mut engine, &[&env[..], &[(bus, "unix:path=/other")]].concat());
        for (name, value) in env {
            assert_eq!(first[name], value, "{name}");
        }
        assert_eq!(first[bus], info.dbus_address);
        let second = environment(&mut engine, &[]);
        assert!(!second.contains_key("FOO") && !second.contains_key("DISPLAY"), "{second:?}");
        assert_eq!(second["WAYLAND_DISPLAY"], info.wayland_socket);
        engine.session_stop();

        let directory = tempfile::tempdir().unwrap();
        engine.session = Some(Session::connect_live(
            "unix:path=/nonexistent".to_owned(),
            "wayland-live".to_owned(),
            directory.path().to_owned(),
            Retention::default(),
        ));
        let live = environment(&mut engine, &[]);
        assert_eq!((&*live["DISPLAY"], &*live["WAYLAND_DISPLAY"]), (DISPLAY, "wayland-live"));
    }

    #[test]
    fn no_shell_reads_a_command() {
        let harness = Harness::new();
        let mut engine = in_virtual_session(&harness);
        let directory = tempfile::tempdir().unwrap();
        let marker = directory.path().join("marker");
        let marker_text = path_text(&marker);
        let command = format!(r"printf '%s\n' 'a b' ';' touch {marker_text} '*' $HOME");
        let expected = ["a b", ";", "touch", &marker_text, "*", "$HOME"];
        assert_eq!(output(&mut engine, &command, &[]), expected);
        let error = runtime(launch(&mut engine, &format!("$(touch {marker_text})"), &[]));
        assert!(error.contains(r#"No such file or directory (os error 2): "$(touch""#), "{error}");
        assert!(!marker.exists());
        engine.session_stop();
    }

    #[test]
    fn a_failed_launch_keeps_the_session() {
        let harness = Harness::new();
        let mut engine = in_virtual_session(&harness);
        assert_eq!(output(&mut engine, "echo before", &[]), ["before"]);
        let before = engine.session_info();
        let too_long = format!("echo {}", "a".repeat(300_000));
        for (command, code) in [("/nonexistent/app", libc::ENOENT), (&*too_long, libc::E2BIG)] {
            let error = runtime(launch(&mut engine, command, &[]));
            let (why, advice) = error.rsplit_once('\n').unwrap();
            assert!(why.starts_with("Failed to launch "), "{}", &why[..100]);
            assert!(why.contains(&format!("(os error {code}): ")), "{}", &why[why.len() - 100..]);
            assert_eq!(advice, "The session is still running; call session_stop to roll back.");
            assert_eq!(engine.session_info(), before);
        }
        assert_eq!(output(&mut engine, "echo ok", &[]), ["ok"]);
        engine.session_stop();
    }

    #[test]
    fn an_unknown_workspace_size_is_left_out() {
        let union = Some(ScreenSize { width: 1700, height: 1400 });
        for (reported, expected) in [(json!([-300, -200, 1700, 1400]), union), (json!(null), None)]
        {
            let kwin = FakeKWin::start(move |_| {
                Answer::Report(json!({"screens": [], "virtual": reported.clone()}))
            });
            let mut warnings = Vec::new();
            assert_eq!(workspace_screen_size(kwin.address(), &mut warnings), expected);
            assert!(warnings.is_empty(), "{warnings:?}");
        }

        let kwin = FakeKWin::start(|_| Answer::Fail("query unavailable"));
        let mut warnings = Vec::new();
        assert_eq!(workspace_screen_size(kwin.address(), &mut warnings), None);
        let [warning] = &warnings[..] else { panic!("one warning: {warnings:?}") };
        assert!(warning.starts_with("workspace size unavailable ("), "{warning}");
        assert!(warning.contains("query unavailable"), "{warning}");
    }

    #[test]
    fn without_a_session_stop_and_info_report_none() {
        let mut engine = Engine::new(0).unwrap();
        assert!(!engine.session_stop().stopped);
        assert_eq!(engine.session_info().session, None);
        assert_eq!(engine.gate(Gate::NoSession), Ok(()));
        assert_eq!(runtime(engine.gate(Gate::Input)), NO_SESSION_TEXT);
    }

    #[test]
    fn a_session_that_ended_by_itself_is_not_just_missing() {
        let mut engine = Engine::after("KWin died (signal: 11 (SIGSEGV))".into()).unwrap();
        let ended = "The session ended: KWin died (signal: 11 (SIGSEGV)).\n\
             Call session_start to begin a new one.";
        for gate in [Gate::Session, Gate::Input, Gate::Clipboard] {
            assert_eq!(runtime(engine.gate(gate)), ended);
        }
        // Once, although both the tool and what runs it look for the reason.
        let list = crate::schema::parse_call("window_list", &serde_json::Map::new()).unwrap();
        assert_eq!(runtime(engine.execute(list, CloseConsent::NotRequired)), ended);
        let info = engine.session_info();
        assert_eq!(info.ended.as_deref(), Some("KWin died (signal: 11 (SIGSEGV))"));

        let stopped = engine.session_stop();
        assert!(!stopped.stopped);
        assert_eq!(stopped.warnings.len(), 1);
        assert_eq!(engine.session_info(), SessionInfoResult::default());
        assert_eq!(runtime(engine.gate(Gate::Session)), NO_SESSION_TEXT);
    }

    #[test]
    fn a_strict_act_names_its_element() {
        for (strict, named) in [
            (json!({}), false),
            (json!({"app": "kcalc", "query": "", "role": "", "states": []}), false),
            (json!({"query": "OK"}), true),
            (json!({"role": "button"}), true),
            (json!({"states": ["focused"]}), true),
        ] {
            let arguments = json!({"element": {"strict": strict}, "action": "Press"});
            let error = execute("element_act", arguments).unwrap_err().to_string();
            assert_eq!(error.starts_with("element_act needs a locator"), !named, "{error}");
        }
    }

    #[test]
    fn a_swipe_has_at_most_the_fingers_kwin_takes() {
        let swipe = |fingers: i64| {
            let point = json!({"x": 1, "y": 2});
            execute("touch_swipe", json!({"from": point, "to": point, "fingers": fingers}))
        };
        // Past the check of the arguments, which comes first.
        assert_eq!(runtime(swipe(16)), NO_SESSION_TEXT);
        for fingers in [17, 1_000_000_000] {
            let expected = format!("touch_swipe fingers must be at most 16, got {fingers}");
            assert_eq!(invalid(swipe(fingers)), expected);
        }
    }

    #[test]
    fn empty_modifiers_are_none() {
        let point = json!({"x": 1, "y": 2});
        for (tool, arguments) in [
            ("pointer_click", json!({"target": point, "modifiers": ""})),
            ("pointer_drag", json!({"from": point, "to": point, "modifiers": ""})),
        ] {
            // Past the check of the arguments, which comes first.
            assert_eq!(runtime(execute(tool, arguments)), NO_SESSION_TEXT, "{tool}");
        }
    }

    // -- window_place --

    fn window(frame: [i64; 4], desktops: &[&str]) -> Window {
        let [x, y, width, height] = frame;
        let frame = Rect { x, y, width, height };
        Window {
            id: WINDOW_ID.to_owned(),
            app_id: "org.kde.kcalc".to_owned(),
            caption: "KCalc".to_owned(),
            kind: WindowKind::Normal,
            active: true,
            frame,
            client: frame,
            moveable: true,
            resizeable: true,
            closeable: true,
            desktops: desktops.iter().map(|id| (*id).to_owned()).collect(),
            on_all_desktops: false,
        }
    }

    #[test]
    fn window_place_checks_its_arguments_before_the_session() {
        let selector = json!({"id": WINDOW_ID});
        for (arguments, expected) in [
            (
                json!({"window": selector}),
                "window_place needs at least one of frame/desktop.\n\
                 Pass frame={x, y, width, height} and/or desktop=<id from desktop_list>.",
            ),
            (
                json!({"window": selector, "frame": {"x": 2147483648i64}}),
                "window_place frame.x must be within the signed 32-bit range, got 2147483648.",
            ),
            (
                json!({"window": selector, "frame": {"y": -2147483649i64}}),
                "window_place frame.y must be within the signed 32-bit range, got -2147483649.",
            ),
            (
                json!({"window": selector, "frame": {"width": 2147483648i64}}),
                "window_place frame.width must be within the signed 32-bit range, \
                 got 2147483648.",
            ),
            (
                json!({"window": {}, "frame": {"x": 1}}),
                "window needs at least one non-empty field \
                 (id, app_id, caption, active or kind).\nUse window_list to find a window id.",
            ),
        ] {
            assert_eq!(invalid(execute("window_place", arguments)), expected);
        }
    }

    /// An engine in a live session on the bus of `kwin`.
    fn connected(kwin: &FakeKWin) -> Engine {
        Engine::in_live_session(kwin.address())
    }

    fn place(kwin: &FakeKWin, arguments: serde_json::Value) -> Result<WindowPlaceResult> {
        let call = parse_call("window_place", arguments.as_object().unwrap()).unwrap();
        match connected(kwin).execute(call, CloseConsent::NotRequired)? {
            ToolResult::WindowPlaceResult(result) => Ok(result),
            _ => panic!("not a placement"),
        }
    }

    fn kcalc(frame: [i64; 4], desktop: &str) -> serde_json::Value {
        record(
            WINDOW_ID,
            json!({"resourceClass": "org.kde.kcalc", "caption": "KCalc", "normal": true,
                   "frame": frame, "desktops": [desktop]}),
        )
    }

    /// Accepts every request on KCalc at (100, 100, 400x300) on the first desktop. The window
    /// queries after the first one, which resolves the selector, get `readback`.
    fn placing(readback: impl Fn() -> Answer + Send + 'static) -> FakeKWin {
        let mut resolved = false;
        FakeKWin::start(move |script| match script {
            "windows" if std::mem::replace(&mut resolved, true) => readback(),
            "windows" => Answer::Report(json!([kcalc([100, 100, 400, 300], D1)])),
            "set_geometry" => Answer::Report(json!({
                "found": true, "app": "org.kde.kcalc", "caption": "KCalc", "moveable": true,
                "resizeable": true, "before": [100, 100, 400, 300]
            })),
            "check_desktop" | "set_desktop" => Answer::Report(json!({
                "windowFound": true, "desktopFound": true, "current": D1, "before": [D1],
                "beforeOnAllDesktops": false
            })),
            "desktops" if matches!(readback(), Answer::Fail(_)) => Answer::Fail("gone"),
            "desktops" => Answer::Report(json!({
                "desktops": [{"id": D1, "name": "Desktop 1", "current": true},
                             {"id": D2, "name": "Desktop 2", "current": false}],
                "current": D1, "window": null
            })),
            other => panic!("unexpected script {other}"),
        })
    }

    #[test]
    fn a_placement_checks_the_desktop_then_sets_the_frame_then_the_desktop() {
        let kwin = placing(|| Answer::Report(json!([kcalc([10, 100, 400, 300], D2)])));
        let arguments = json!({"window": {"id": WINDOW_ID}, "frame": {"x": 10}, "desktop": D2});
        let result = place(&kwin, arguments).unwrap();
        assert_eq!(result.applied, PlaceApplied { frame: Some(true), desktop: Some(true) });
        assert!(result.pending.is_empty());
        assert_eq!(result.observation_error, None);
        let window = result.window.unwrap();
        assert_eq!((window.frame.x, window.desktops), (10, vec![D2.to_owned()]));
        assert_eq!(
            kwin.scripts(),
            ["windows", "check_desktop", "set_geometry", "set_desktop", "windows", "desktops"]
        );
    }

    #[test]
    fn a_placement_that_cannot_be_read_back_is_data() {
        let selector = json!({"id": WINDOW_ID});
        let kwin = placing(|| Answer::Fail("gone"));
        let arguments = json!({"window": selector, "frame": {"x": 10, "width": 500}});
        let result = place(&kwin, arguments).unwrap();
        assert_eq!(result.window, None);
        assert_eq!(result.applied, PlaceApplied { frame: Some(false), desktop: None });
        assert_eq!(result.pending, ["x", "width"]);
        assert_eq!(result.before.frame, Rect { x: 100, y: 100, width: 400, height: 300 });
        let error = result.observation_error.clone().unwrap();
        assert!(error.contains("gone"), "{error}");
        let text = ToolResult::WindowPlaceResult(result).render();
        let observed = format!("observation failed: {error} (the window may already have moved)");
        assert!(text.contains(&observed), "{text}");

        let kwin = placing(|| Answer::Fail("gone"));
        let arguments = json!({"window": selector, "frame": {"y": 20}, "desktop": D2});
        let result = place(&kwin, arguments).unwrap();
        assert_eq!(result.window, None);
        assert!(result.observation_error.is_some());
        assert_eq!(result.applied, PlaceApplied { frame: Some(false), desktop: Some(false) });
        assert_eq!(result.pending, ["y"]);
        assert_eq!(result.requested_desktop.as_deref(), Some(D2));
        assert_eq!(result.current_desktop_after, None);
        assert_eq!(result.before.desktops, [D1]);

        // The window vanished: that is an observation, not a failure to observe.
        let kwin = placing(|| Answer::Report(json!([])));
        let result = place(&kwin, json!({"window": selector, "frame": {"x": 10}})).unwrap();
        assert_eq!((&result.window, &result.observation_error), (&None, &None));
        assert_eq!(result.applied.frame, Some(false));
        let text = ToolResult::WindowPlaceResult(result).render();
        assert!(text.contains("observed: window no longer exists"), "{text}");
    }

    #[test]
    fn a_refused_placement_assigns_nothing() {
        let related =
            json!([{"id": "{dlg}", "app": "a", "caption": "About KCalc", "desktops": [D1]}]);
        for (reply, expected) in [
            (json!({"refused": "unsupported"}), "Refused: a window with an unresolvable"),
            (json!({"refused": "related", "related": related}), "Refused: KWin would also move 1"),
            (json!({"desktopFound": false}), "No virtual desktop with id"),
        ] {
            let kwin = FakeKWin::start(move |script| match script {
                "windows" => Answer::Report(json!([kcalc([100, 100, 400, 300], D1)])),
                "desktops" => {
                    Answer::Report(json!({"desktops": [], "current": D1, "window": null}))
                }
                "check_desktop" => {
                    let mut checked = json!({
                        "windowFound": true, "desktopFound": true, "current": D1,
                        "before": [D1], "beforeOnAllDesktops": false
                    });
                    for (name, value) in reply.as_object().unwrap() {
                        checked[name] = value.clone();
                    }
                    Answer::Report(checked)
                }
                other => panic!("unexpected script {other}"),
            });
            let arguments = json!({"window": {"id": WINDOW_ID}, "frame": {"x": 0}, "desktop": D2});
            let error = runtime(place(&kwin, arguments));
            assert!(error.starts_with(expected), "{error}");
            let scripts = kwin.scripts();
            assert_eq!(scripts[..2], ["windows", "check_desktop"]);
            assert!(!scripts.iter().any(|script| script.starts_with("set_")), "{scripts:?}");
        }

        // An ambiguous selector does not even get that far.
        let twin = record("{k2}", json!({"resourceClass": "org.kde.kcalc", "normal": true}));
        let windows = json!([kcalc([100, 100, 400, 300], D1), twin]);
        let kwin = FakeKWin::start(move |_| Answer::Report(windows.clone()));
        let arguments = json!({"window": {"app_id": "kcalc"}, "frame": {"x": 0}});
        let error = invalid(place(&kwin, arguments));
        assert!(error.starts_with("2 windows match {app_id=\"kcalc\"}: "), "{error}");
        assert_eq!(kwin.scripts(), ["windows"]);
    }

    #[test]
    fn a_failed_desktop_query_is_an_error() {
        let kwin = FakeKWin::start(|_| Answer::Report(json!({})));
        assert_eq!(
            runtime(connected(&kwin).desktop_list()),
            "Virtual desktops unavailable: KWin returned a malformed desktop list: {}"
        );
    }

    #[test]
    fn an_oversize_frame_names_the_workspace_limit() {
        let reply = GeometryReply {
            found: true,
            app: None,
            caption: None,
            moveable: None,
            resizeable: None,
            before: None,
            rejected: Some("width".to_owned()),
            limit: Some(1280.0),
        };
        let frame = PartialRect { width: Some(5000), ..PartialRect::default() };
        assert_eq!(
            invalid(check_geometry_reply(WINDOW_ID, &frame, &reply)),
            "window_place frame.width must be at most 1280 (the KWin workspace width; \
             start the session with a larger screen for bigger windows), got 5000."
        );
    }

    #[test]
    fn desktop_refusals_name_the_reason() {
        let accepted = SetDesktopReply {
            window_found: true,
            desktop_found: true,
            current: D1.to_owned(),
            before: Some(vec![D1.to_owned()]),
            before_on_all_desktops: Some(false),
            refused: None,
            related: None,
        };
        let known = || Some(vec![D1.to_owned(), D2.to_owned()]);
        assert_eq!(check_desktop_reply(WINDOW_ID, D2, &accepted, known), Ok(()));

        let unsupported =
            SetDesktopReply { refused: Some(DesktopRefusal::Unsupported), ..accepted.clone() };
        assert_eq!(
            runtime(check_desktop_reply(WINDOW_ID, D2, &unsupported, known)),
            "Refused: a window with an unresolvable transient relationship (X11 group \
             transient) exists, so KWin could move windows besides \"{k1}\"; nothing was changed."
        );
        let related = SetDesktopReply {
            refused: Some(DesktopRefusal::Related),
            related: Some(vec![RelatedWindow {
                id: "{dlg}".to_owned(),
                app: "org.kde.kcalc".to_owned(),
                caption: "About KCalc".to_owned(),
                desktops: vec![D1.to_owned()],
            }]),
            ..accepted.clone()
        };
        assert_eq!(
            runtime(check_desktop_reply(WINDOW_ID, D2, &related, known)),
            "Refused: KWin would also move 1 related window(s) of \"{k1}\" (transient or modal \
             relationships): {dlg} org.kde.kcalc \"About KCalc\"; nothing was changed."
        );
        let unknown = SetDesktopReply { desktop_found: false, ..accepted.clone() };
        assert_eq!(
            runtime(check_desktop_reply(WINDOW_ID, "nope", &unknown, known)),
            format!(
                "No virtual desktop with id \"nope\" (unknown desktop id); nothing was changed.\n\
                 Use an id from desktop_list: \"{D1}\", \"{D2}\"."
            )
        );
        let gone = SetDesktopReply { window_found: false, ..accepted };
        assert_eq!(
            runtime(check_desktop_reply(WINDOW_ID, D2, &gone, known)),
            "No window with id \"{k1}\"."
        );
    }

    #[test]
    fn placement_is_judged_by_the_readback() {
        let requested = [("x", 10), ("width", 500)];
        let outcome = |frame, desktop| PlaceApplied { frame, desktop };

        let moved = window([10, 100, 500, 300], &[D2]);
        assert_eq!(
            placement_outcome(&requested, Some(D2), Some(&moved), false),
            (outcome(Some(true), Some(true)), vec![])
        );
        let partly = window([10, 100, 400, 300], &[D1, D2]);
        assert_eq!(
            placement_outcome(&requested, Some(D2), Some(&partly), false),
            (outcome(Some(false), Some(false)), vec!["width".to_owned()])
        );
        // The readback failed: everything may still be pending.
        assert_eq!(
            placement_outcome(&requested, None, None, true),
            (outcome(Some(false), None), vec!["x".to_owned(), "width".to_owned()])
        );
        // The window vanished: nothing is pending any more, and nothing was applied.
        assert_eq!(
            placement_outcome(&requested, None, None, false),
            (outcome(Some(false), None), vec![])
        );
        assert_eq!(
            placement_outcome(&[], Some(D2), Some(&moved), false),
            (outcome(None, Some(true)), vec![])
        );
    }

    #[test]
    fn a_live_session_closes_only_with_accepted_consent() {
        use CloseConsent::{Accepted, Declined, NotRequired, Unsupported};
        assert_eq!(effective_consent(true, NotRequired), Unsupported);
        assert_eq!(effective_consent(true, Accepted), Accepted);
        assert_eq!(effective_consent(true, Declined), Declined);
        assert_eq!(effective_consent(false, NotRequired), NotRequired);
    }

    // -- Input --

    /// An engine whose input goes to a recording client. Nothing asks the KWin of its session.
    struct WithInput {
        engine: Engine,
        client: FakeClient,
        _kwin: FakeKWin,
    }

    impl WithInput {
        fn new() -> Self {
            let kwin = FakeKWin::start(|_| Answer::Fail("not asked"));
            let mut engine = connected(&kwin);
            let (input, client) = input_setup();
            engine.input = Some(input);
            Self { engine, client, _kwin: kwin }
        }

        fn call(&mut self, tool: &str, arguments: serde_json::Value) -> Result<ToolResult> {
            self.engine.call(tool, arguments)
        }

        /// The structured result, the text, and what was sent.
        fn done(
            &mut self,
            tool: &str,
            arguments: serde_json::Value,
        ) -> (serde_json::Value, String, Vec<Event>) {
            let result = self.call(tool, arguments).unwrap();
            (result.structured(), result.render(), self.client.take())
        }

        fn hold_left_and_shift(&mut self) {
            let target = json!({"x": 10, "y": 10});
            self.call("pointer_hold", json!({"phase": "press", "target": target})).unwrap();
            self.call("keyboard_hold", json!({"phase": "press", "keys": "shift"})).unwrap();
            self.client.take();
        }
    }

    #[test]
    fn every_input_result_reports_what_is_held() {
        let a = json!({"x": 10, "y": 10});
        let b = json!({"x": 50, "y": 60});
        let held = json!({"buttons": ["left"], "keys": ["shift"]});
        let mut session = WithInput::new();
        session.hold_left_and_shift();
        for (tool, arguments) in [
            ("pointer_click", json!({"target": b, "button": "right"})),
            ("pointer_scroll", json!({"target": b, "delta": 1})),
            ("pointer_drag", json!({"from": a, "to": b, "button": "right"})),
            ("pointer_hold", json!({"phase": "move", "target": b})),
            ("keyboard_press", json!({"keys": "a"})),
            ("keyboard_type", json!({"text": "a"})),
            ("keyboard_hold", json!({"phase": "press", "keys": "shift"})),
            ("touch_tap", json!({"target": b})),
            ("touch_swipe", json!({"from": a, "to": b, "duration_ms": 0})),
            ("touch_pinch", json!({"center": b, "start_distance": 20, "end_distance": 9})),
        ] {
            let (result, text, _) = session.done(tool, arguments);
            assert_eq!((&result["tool"], &result["held"]), (&json!(tool), &held), "{tool}");
            assert!(text.contains("\nStill held: left, shift"), "{tool}: {text}");
            // Only a gesture that moves the pointer drags what is held.
            let moves = ["pointer_click", "pointer_scroll", "pointer_drag"].contains(&tool);
            let warnings = if moves { json!(["moved while left was held"]) } else { json!([]) };
            assert_eq!(result["warnings"], warnings, "{tool}");
        }
        let (info, text, sent) = session.done("session_info", json!({}));
        assert_eq!(info["held"], held);
        assert!(text.ends_with("\nStill held: left, shift"), "{text}");
        assert!(sent.is_empty());

        for (tool, arguments, held) in [
            ("pointer_hold", json!({"phase": "release", "target": b}), json!(["shift"])),
            ("keyboard_hold", json!({"phase": "release", "keys": "shift"}), json!([])),
        ] {
            let (result, _, _) = session.done(tool, arguments);
            assert_eq!(result["held"], json!({"buttons": [], "keys": held}));
            assert_eq!(result["changed"], json!(true));
        }
    }

    #[test]
    fn refused_input_sends_nothing_and_leaves_the_holds() {
        let p = json!({"x": 1, "y": 2});
        let left = "left is held by pointer_hold; release it first.";
        let shift = "shift is held by keyboard_hold; release it first.";
        let cases = [
            ("pointer_move", json!({"target": p}), "pointer_move refused: left is held"),
            ("pointer_click", json!({"target": p}), left),
            ("pointer_drag", json!({"from": p, "to": p}), left),
            ("pointer_click", json!({"target": p, "button": "right", "modifiers": "shift"}), shift),
            (
                "pointer_drag",
                json!({"from": p, "to": p, "button": "right", "modifiers": "ctrl+shift"}),
                shift,
            ),
            ("keyboard_press", json!({"keys": "ctrl+shift+c"}), shift),
            ("keyboard_type", json!({"text": "aA!"}), shift),
            (
                "pointer_hold",
                json!({"phase": "move", "target": p, "button": "right"}),
                "refused: right is not held.",
            ),
            ("pointer_click", json!({"target": {"ref": "e9.9"}}), "Stale ref e9.9"),
            ("pointer_click", json!({"target": p, "button": "back"}), "button must be"),
            ("pointer_click", json!({"target": p, "count": 4}), "count must be"),
            ("pointer_click", json!({"target": p, "modifiers": "ctrl+"}), "Unknown modifier: \"\""),
            (
                "pointer_drag",
                json!({"from": p, "to": p, "modifiers": "hyper"}),
                "Unknown modifier: \"hyper\"",
            ),
            ("pointer_scroll", json!({"target": p, "delta": 559_241}), "delta 559241 is too large"),
            ("keyboard_press", json!({"keys": "ctrl+nokey"}), "Unknown key: ctrl+nokey"),
            (
                "keyboard_hold",
                json!({"phase": "press", "keys": "ctrl+nokey"}),
                "Unknown key: ctrl+nokey",
            ),
            (
                "keyboard_hold",
                json!({"phase": "release", "keys": "shift+nokey"}),
                "Unknown key: shift+nokey",
            ),
            (
                "keyboard_type",
                json!({"text": "a\rb€"}),
                "keyboard_type cannot type \"\\r\" (U+000D), \"€\" (U+20AC).\nRetry with method=\"unicode\".",
            ),
            (
                "keyboard_type",
                json!({"text": "a\0b"}),
                "keyboard_type cannot type \"\\u0000\" (U+0000).",
            ),
            (
                "keyboard_type",
                json!({"text": "a\0b", "method": "unicode"}),
                "text must not contain NUL characters",
            ),
            ("touch_swipe", json!({"from": p, "to": p, "fingers": 17}), "fingers must be at most"),
        ];
        let mut session = WithInput::new();
        session.hold_left_and_shift();
        for (tool, arguments, expected) in cases {
            let context = format!("{tool} {arguments}");
            let error = session.call(tool, arguments).unwrap_err().to_string();
            assert!(error.contains(expected), "{context}: {error}");
            assert!(session.client.take().is_empty(), "{context}");
        }
        let held = session.engine.held();
        assert_eq!((held.buttons, held.keys), (vec!["left".to_owned()], vec!["shift".to_owned()]));
    }

    #[test]
    fn a_held_key_does_not_keep_the_pointer_from_moving() {
        let mut session = WithInput::new();
        session.call("keyboard_hold", json!({"phase": "press", "keys": "?"})).unwrap();
        session.client.take();
        let (_, text, sent) = session.done("pointer_move", json!({"target": {"x": 7, "y": 9}}));
        assert_eq!(text, "Mouse moved to (7, 9)\nStill held: shift, /");
        assert_eq!(sent, [Event::Motion(6.0, 9.0), Event::Motion(7.0, 9.0)]);
    }

    #[test]
    fn a_hold_says_whether_it_changed_anything() {
        let mut session = WithInput::new();
        let target = json!({"x": 1, "y": 2});
        for (tool, control) in
            [("pointer_hold", json!({"target": target})), ("keyboard_hold", json!({"keys": "a"}))]
        {
            for (phase, changed) in
                [("press", true), ("press", false), ("release", true), ("release", false)]
            {
                let mut arguments = control.clone();
                arguments["phase"] = json!(phase);
                let (result, text, _) = session.done(tool, arguments);
                assert_eq!(result["changed"], json!(changed), "{text}");
            }
        }
    }

    #[test]
    fn scroll_steps_are_at_least_one_and_reported() {
        let target = json!({"x": 300, "y": 200});
        let mut session = WithInput::new();
        for steps in [0, -4] {
            let arguments = json!({"target": target, "delta": 1, "steps": steps});
            let (result, _, sent) = session.done("pointer_scroll", arguments);
            assert_eq!(result["steps"], json!(1));
            assert_eq!(sent[2..], [Event::Scroll(0.0, 15.0), Event::ScrollStop]);
        }
        let arguments =
            json!({"target": target, "delta": -2, "axis": "horizontal", "unit": "detent"});
        let (_, _, sent) = session.done("pointer_scroll", arguments);
        assert_eq!(sent[2..], [Event::ScrollDiscrete(-240, 0), Event::ScrollStop]);
    }

    #[test]
    fn empty_text_presses_nothing() {
        let mut session = WithInput::new();
        for method in ["keys", "unicode"] {
            let (result, _, sent) =
                session.done("keyboard_type", json!({"text": "", "method": method}));
            assert_eq!((&result["chars"], &result["echo"]), (&json!(0), &json!("\"\"")));
            assert!(sent.is_empty(), "{method}: {sent:?}");
        }
    }

    #[test]
    fn a_lost_input_connection_is_reported_by_info_and_by_stop() {
        let mut session = WithInput::new();
        session.hold_left_and_shift();
        let (info, _, _) = session.done("session_info", json!({}));
        assert_eq!(info["session"]["input_backend"], json!("eis"));

        session.client.state().disconnected = true;
        let (info, _, _) = session.done("session_info", json!({}));
        assert_eq!(info["warnings"], json!([EIS_DISCONNECTED_WARNING, LIVE_GONE_TEXT]));
        assert_eq!(info["held"], json!({"buttons": [], "keys": []}));
        assert_eq!(info["session"]["input_backend"], json!(null));

        let (stopped, _, _) = session.done("session_stop", json!({}));
        assert_eq!(stopped["warnings"], json!([EIS_DISCONNECTED_WARNING]));
        assert_eq!(stopped["released"], json!({"buttons": [], "keys": []}));
    }

    #[test]
    fn a_replaced_device_is_reported_and_nothing_is_sent() {
        let mut session = WithInput::new();
        session.hold_left_and_shift();
        session.client.state().lost_roles = vec![Role::Pointer];
        let warning = "KWin replaced the EIS pointer device: held left stays pressed";
        for warnings in [json!([warning]), json!([])] {
            let (info, _, sent) = session.done("session_info", json!({}));
            assert_eq!(info["warnings"], warnings);
            assert_eq!(info["held"], json!({"buttons": ["left"], "keys": ["shift"]}));
            assert!(sent.is_empty());
        }
    }

    #[test]
    fn a_stop_releases_what_is_held_and_gives_apps_time_to_handle_it() {
        let mut session = WithInput::new();
        session.hold_left_and_shift();
        let (stopped, _, sent) = session.done("session_stop", json!({}));
        assert_eq!(stopped["released"], json!({"buttons": ["left"], "keys": ["shift"]}));
        assert_eq!(sent, [Event::Key(42, false), Event::Button(0x110, false)]);
        // GTK 3 crashes when the accessibility client leaves while it handles a key.
        let closed = session.client.state().closed.expect("the connection is closed");
        assert!(closed.elapsed() >= INPUT_SETTLE, "{:?}", closed.elapsed());
    }

    // -- window_focus and window_close --

    impl Engine {
        /// An engine in a live session on this bus, without input and without a compositor.
        pub(crate) fn in_live_session(dbus_address: &str) -> Self {
            let mut engine = Self::new(0).unwrap();
            engine.session = Some(Session::connect_live(
                dbus_address.to_owned(),
                "/nonexistent/wayland-unused".to_owned(),
                PathBuf::from("/nonexistent"),
                Retention::default(),
            ));
            engine
        }

        /// An engine in a live session on this bus, whose elements `a11y` reads.
        pub(crate) fn with_elements(
            dbus_address: &str,
            wayland_socket: &Path,
            a11y: Accessibility,
        ) -> Self {
            let session = Session::connect_live(
                dbus_address.to_owned(),
                path_text(wayland_socket),
                PathBuf::from("/nonexistent"),
                Retention::default(),
            );
            Self { session: Some(session), a11y, ..Self::new(0).unwrap() }
        }

        pub(crate) fn call(
            &mut self,
            tool: &str,
            arguments: serde_json::Value,
        ) -> Result<ToolResult> {
            let call = parse_call(tool, arguments.as_object().unwrap())?;
            self.execute(call, CloseConsent::NotRequired)
        }
    }

    #[test]
    fn every_window_mutator_refuses_an_empty_selector_before_the_session() {
        for (tool, rest) in [
            ("window_focus", json!({})),
            ("window_close", json!({})),
            ("window_place", json!({"desktop": D2})),
        ] {
            for selector in [json!({}), json!({"id": null, "app_id": null}), json!({"caption": ""})]
            {
                let mut arguments = rest.clone();
                arguments["window"] = selector;
                let error = invalid(execute(tool, arguments));
                assert!(error.starts_with("window needs at least one non-empty field"), "{error}");
            }
        }
    }

    fn focus(kwin: &FakeKWin, selector: serde_json::Value) -> Result<WindowFocusResult> {
        let arguments = json!({"window": selector});
        let call = parse_call("window_focus", arguments.as_object().unwrap()).unwrap();
        match connected(kwin).execute(call, CloseConsent::NotRequired)? {
            ToolResult::WindowFocusResult(result) => Ok(result),
            _ => panic!("not a focus result"),
        }
    }

    /// Knows KCalc until it is activated, then gives `readback`.
    fn focusing(readback: impl Fn() -> Answer + Send + 'static) -> FakeKWin {
        let mut activated = false;
        FakeKWin::start(move |script| match script {
            "windows" if activated => readback(),
            "windows" => Answer::Report(json!([kcalc([100, 100, 400, 300], D1)])),
            "activate" => {
                activated = true;
                Answer::Report(json!({"found": true}))
            }
            other => panic!("unexpected script {other}"),
        })
    }

    #[test]
    fn a_focus_reports_what_is_read_back() {
        let selector = json!({"app_id": "kcalc"});
        let kwin = focusing(|| {
            let active = json!({"resourceClass": "org.kde.kcalc", "active": true});
            Answer::Report(json!([record("{other}", json!({})), record(WINDOW_ID, active)]))
        });
        let result = focus(&kwin, selector.clone()).unwrap();
        assert_eq!((result.window_id.as_str(), result.observation_error), (WINDOW_ID, None));
        let window = result.window.unwrap();
        assert_eq!((window.id.as_str(), window.active), (WINDOW_ID, true));
        assert_eq!(kwin.scripts(), ["windows", "activate", "windows"]);
        assert!(kwin.sources("activate")[0].contains(&format!("var target = \"{WINDOW_ID}\";")));

        // The window closed itself when it got the focus.
        let result = focus(&focusing(|| Answer::Report(json!([]))), selector.clone()).unwrap();
        assert_eq!((result.window, result.observation_error), (None, None));

        let result = focus(&focusing(|| Answer::Fail("gone")), selector).unwrap();
        assert_eq!(result.window, None);
        assert!(result.observation_error.unwrap().contains("gone"));
    }

    #[test]
    fn a_focus_without_exactly_one_window_activates_nothing() {
        let kwin = FakeKWin::start(|_| {
            let twin = record("{k2}", json!({"resourceClass": "org.kde.kcalc", "popup": true}));
            Answer::Report(json!([kcalc([100, 100, 400, 300], D1), twin]))
        });
        let error = invalid(focus(&kwin, json!({"app_id": "kcalc"})));
        assert!(error.starts_with("2 windows match {app_id=\"kcalc\"}: "), "{error}");
        let error = invalid(focus(&kwin, json!({"app_id": "nope"})));
        assert_eq!(error, "No window matches {app_id=\"nope\"}.\nList windows with window_list.");
        assert_eq!(kwin.scripts(), ["windows", "windows"]);
    }

    #[test]
    fn a_failed_window_query_names_the_cause() {
        let kwin = FakeKWin::start(|_| Answer::Fail("no scripting"));
        for tool in ["window_list", "window_focus", "window_close"] {
            let arguments = match tool {
                "window_list" => json!({}),
                _ => json!({"window": {"id": WINDOW_ID}}),
            };
            let call = parse_call(tool, arguments.as_object().unwrap()).unwrap();
            let error = runtime(connected(&kwin).execute(call, CloseConsent::Accepted));
            assert!(error.starts_with("Window list unavailable: "), "{tool}: {error}");
            assert!(error.contains("no scripting"), "{tool}: {error}");
        }
    }

    fn close(
        kwin: &FakeKWin,
        selector: serde_json::Value,
        consent: CloseConsent,
    ) -> Result<WindowCloseResult> {
        let arguments = json!({"window": selector});
        let call = parse_call("window_close", arguments.as_object().unwrap()).unwrap();
        match connected(kwin).execute(call, consent)? {
            ToolResult::WindowCloseResult(result) => Ok(result),
            _ => panic!("not a close result"),
        }
    }

    /// Lists KCalc and a panel that cannot be closed; answers a close request with `reply`.
    fn closing(reply: serde_json::Value) -> FakeKWin {
        FakeKWin::start(move |script| match script {
            "windows" => Answer::Report(json!([
                kcalc([100, 100, 400, 300], D1),
                record("{panel}", json!({"dock": true, "closeable": false})),
            ])),
            "close" => Answer::Report(reply.clone()),
            other => panic!("unexpected script {other}"),
        })
    }

    #[test]
    fn a_live_close_is_requested_only_with_consent() {
        let selector = json!({"id": WINDOW_ID});
        let reply = json!({"found": true, "closeable": true, "app": "kcalc", "caption": "new"});
        let kwin = closing(reply);
        let result = close(&kwin, selector.clone(), CloseConsent::Accepted).unwrap();
        assert_eq!((result.requested, result.refusal), (true, None));
        assert_eq!(result.consent, Some(CloseConsent::Accepted));
        // As KWin named the window when it was asked to close.
        assert_eq!(result.caption.as_deref(), Some("new"));
        assert_eq!(kwin.scripts(), ["windows", "close"]);
        assert!(kwin.sources("close")[0].contains(&format!("var target = \"{WINDOW_ID}\";")));

        for (given, reported) in [
            (CloseConsent::NotRequired, CloseConsent::Unsupported),
            (CloseConsent::Unsupported, CloseConsent::Unsupported),
            (CloseConsent::Declined, CloseConsent::Declined),
            (CloseConsent::Cancelled, CloseConsent::Cancelled),
            (CloseConsent::NotConfirmed, CloseConsent::NotConfirmed),
        ] {
            let kwin = closing(json!(null));
            let result = close(&kwin, selector.clone(), given).unwrap();
            assert_eq!((result.requested, result.consent), (false, Some(reported)));
            assert_eq!(result.refusal, Some(CloseRefusal::NoConsent));
            assert_eq!(kwin.scripts(), ["windows"]);
        }
    }

    #[test]
    fn a_window_that_cannot_be_closed_is_a_refusal() {
        let outcome = |kwin: &FakeKWin, id: &str| {
            let result = close(kwin, json!({"id": id}), CloseConsent::Accepted).unwrap();
            assert!(!result.requested, "{result:?}");
            result.refusal.unwrap()
        };
        let kwin = closing(json!(null));
        assert_eq!(outcome(&kwin, "{panel}"), CloseRefusal::NotCloseable);
        assert_eq!(outcome(&kwin, "{nope}"), CloseRefusal::NoWindow);
        assert_eq!(kwin.scripts(), ["windows", "windows"]);

        // It vanished, or changed, after it was listed.
        let kwin = closing(json!({"found": false}));
        assert_eq!(outcome(&kwin, WINDOW_ID), CloseRefusal::NoWindow);
        let kwin = closing(json!({"found": true, "closeable": false}));
        assert_eq!(outcome(&kwin, WINDOW_ID), CloseRefusal::NotCloseable);

        // Only an id may name no window; any other selector has to match.
        let error = invalid(close(&kwin, json!({"app_id": "nope"}), CloseConsent::Accepted));
        assert_eq!(error, "No window matches {app_id=\"nope\"}.\nList windows with window_list.");
    }

    #[test]
    fn an_unreachable_compositor_is_reported() {
        let call = parse_call("wayland_list", json!({}).as_object().unwrap()).unwrap();
        let mut engine = Engine::in_live_session("unix:path=/nonexistent");
        assert_eq!(
            runtime(engine.execute(call, CloseConsent::NotRequired)),
            format!(
                "wayland-info failed: failed to create display: No such file or directory\n\
                 {LIVE_GONE_TEXT}"
            )
        );
    }

    // ── Capture ─────────────────────────────────────────────────────────

    fn screen(_: usize) -> WorkspaceTopology {
        let output = OutputGeometry {
            name: "Virtual-0".to_owned(),
            x: 0.0,
            y: 0.0,
            width: 640.0,
            height: 400.0,
            scale: 1.0,
        };
        WorkspaceTopology::new(vec![output], None).unwrap()
    }

    /// An engine whose saved images have at most 320 pixels per edge by default.
    fn capturing(kwin: &FakeScreen, directory: &Path) -> Engine {
        let mut engine = Engine::new(320).unwrap();
        engine.session = Some(Session::connect_live(
            kwin.address().to_owned(),
            "/nonexistent/wayland-0".to_owned(),
            directory.to_owned(),
            Retention::default(),
        ));
        engine
    }

    fn capture_option(arguments: serde_json::Value) -> Capture {
        serde_json::from_value(arguments).unwrap()
    }

    fn screenshot(engine: &mut Engine, arguments: serde_json::Value) -> Result<Frame> {
        let call = parse_call("screen_capture", arguments.as_object().unwrap()).unwrap();
        match engine.execute(call, CloseConsent::NotRequired)? {
            ToolResult::ScreenCaptureResult(result) => Ok(result.frame),
            _ => panic!("not a capture"),
        }
    }

    #[test]
    fn capture_options_are_those_of_screen_capture() {
        let kwin = FakeScreen::start(screen, |_| Shot::Workspace);
        let directory = tempfile::tempdir().unwrap();
        let mut engine = capturing(&kwin, directory.path());
        let region = json!({"x": 10, "y": 20, "width": 300, "height": 200});
        for (options, size, scale, origin) in [
            (json!({}), (320, 200), 0.5, (0, 0)),
            (json!({"max_edge": null}), (320, 200), 0.5, (0, 0)),
            (json!({"max_edge": 0}), (640, 400), 1.0, (0, 0)),
            (json!({"max_edge": 160}), (160, 100), 0.25, (0, 0)),
            (json!({"region": region}), (300, 200), 1.0, (10, 20)),
            (
                json!({"region": region, "max_edge": 150, "include_cursor": true}),
                (150, 100),
                0.5,
                (10, 20),
            ),
        ] {
            let shot = screenshot(&mut engine, options.clone()).unwrap();
            let mut burst = options.clone();
            burst["delays_ms"] = json!([0]);
            let mut warnings = Vec::new();
            let frames = engine.capture(Some(&capture_option(burst)), &mut warnings);
            assert_eq!((frames.len(), warnings.len()), (1, 0), "{options}");
            let mapping = ImageMapping { scale, origin: Point { x: origin.0, y: origin.1 } };
            for frame in [&shot, &frames[0]] {
                assert_eq!((frame.width, frame.height), size, "{options}");
                assert_eq!(frame.mapping, Some(mapping), "{options}");
            }
            assert_eq!(shot.coordinate_space, frames[0].coordinate_space);
            assert_eq!(fs::read(&shot.path).unwrap(), fs::read(&frames[0].path).unwrap());
            assert_eq!((shot.delay_ms, frames[0].delay_ms), (None, Some(0)));
            let cursor = options.get("include_cursor").is_some();
            let requests = kwin.requests();
            assert!(requests.iter().rev().take(2).all(|r| r.include_cursor == cursor));
        }
    }

    #[test]
    fn a_region_outside_the_workspace_leaves_no_file() {
        let kwin = FakeScreen::start(screen, |_| Shot::Workspace);
        let directory = tempfile::tempdir().unwrap();
        let mut engine = capturing(&kwin, directory.path());
        let region = json!({"x": 640, "y": 0, "width": 10, "height": 10});
        assert_eq!(
            invalid(screenshot(&mut engine, json!({"region": region}))),
            "Region (640, 0, 10x10) is outside the captured workspace (0, 0, 640x400)"
        );
        assert_eq!(fs::read_dir(directory.path()).unwrap().count(), 0);
    }

    #[test]
    fn a_window_capture_needs_exactly_one_window_and_no_region() {
        let kwin = FakeKWin::start(|_| {
            let twin = record("{k2}", json!({"resourceClass": "org.kde.kcalc", "popup": true}));
            Answer::Report(json!([kcalc([100, 100, 400, 300], D1), twin]))
        });
        let refused = |arguments| invalid(screenshot(&mut connected(&kwin), arguments));
        let region = json!({"x": 0, "y": 0, "width": 10, "height": 10});
        assert_eq!(
            refused(json!({"window": {"app_id": "kcalc"}, "region": region})),
            "Pass either window or region, not both."
        );
        let error = refused(json!({"window": {}}));
        assert!(error.starts_with("window needs at least one non-empty field"), "{error}");
        assert!(kwin.scripts().is_empty());

        let error = refused(json!({"window": {"app_id": "kcalc"}}));
        assert!(error.starts_with("2 windows match {app_id=\"kcalc\"}: "), "{error}");
        let error = refused(json!({"window": {"app_id": "nope"}}));
        assert!(error.starts_with("No window matches {app_id=\"nope\"}."), "{error}");
        assert_eq!(kwin.scripts(), ["windows", "windows"]);
    }

    /// The action is done by then; an error would make the caller repeat it.
    #[test]
    fn a_failed_capture_is_a_warning_and_publishes_nothing() {
        let kwin =
            FakeScreen::start(screen, |n| if n == 1 { Shot::Workspace } else { Shot::Refused });
        let directory = tempfile::tempdir().unwrap();
        let mut engine = capturing(&kwin, directory.path());
        let mut warnings = vec!["earlier".to_owned()];
        let frames =
            engine.capture(Some(&capture_option(json!({"delays_ms": [0, 1]}))), &mut warnings);
        assert_eq!((frames.len(), warnings.len()), (0, 2));
        assert!(
            warnings[1].starts_with(
                "frame capture failed after the action: Frame burst capture failed: ScreenShot2 ("
            ),
            "{}",
            warnings[1]
        );
        assert_eq!(kwin.requests().len(), 2);
        assert_eq!(fs::read_dir(directory.path()).unwrap().count(), 0);
    }

    #[test]
    fn a_region_of_an_unproven_mapping_is_never_a_frame() {
        let kwin = FakeScreen::start(screen, |_| Shot::Scaled(1.5));
        let directory = tempfile::tempdir().unwrap();
        let mut engine = capturing(&kwin, directory.path());
        let region = json!({"x": 0, "y": 0, "width": 10, "height": 10});
        let error = runtime(screenshot(&mut engine, json!({"region": region})));
        assert!(error.contains("coordinate mapping cannot be proven"), "{error}");
        let mut warnings = Vec::new();
        let options = capture_option(json!({"delays_ms": [0], "region": region}));
        assert!(engine.capture(Some(&options), &mut warnings).is_empty());
        assert!(
            warnings[0].starts_with(
                "frame capture failed after the action: Cannot crop to a region: Coordinate \
                 space: unavailable (ScreenShot2 returned 640x400 at scale 1.5"
            ),
            "{warnings:?}"
        );
        assert_eq!(fs::read_dir(directory.path()).unwrap().count(), 0);
    }

    #[test]
    fn no_delays_take_no_frame() {
        let kwin = FakeScreen::start(screen, |_| Shot::Workspace);
        let directory = tempfile::tempdir().unwrap();
        let mut engine = capturing(&kwin, directory.path());
        let mut warnings = Vec::new();
        assert!(engine.capture(None, &mut warnings).is_empty());
        let empty = capture_option(json!({"delays_ms": []}));
        assert!(engine.capture(Some(&empty), &mut warnings).is_empty());
        assert_eq!((warnings.len(), kwin.requests().len()), (0, 0));
    }

    #[test]
    fn unicode_text_with_nul_is_refused_before_the_session() {
        let arguments = json!({"text": "a\0b", "method": "unicode"});
        assert_eq!(
            invalid(execute("keyboard_type", arguments)),
            "text must not contain NUL characters"
        );
    }
}
