use std::{
    path::{Path, PathBuf},
    process::Command,
    sync::{Mutex, OnceLock},
};

use serde_json::{json, Value};
use tokio::process::Command as AsyncCommand;

use crate::{log_error, log_info, truncate_log_text};

// Tools (ffmpeg/ffprobe/yt-dlp + the ffmpeg-shared DLLs that nelux loads via
// os.add_dll_directory) are no longer bundled inside the installer. They live
// in the per-user app_local_data_dir and are downloaded on first launch by
// the tools gate (see src-tauri/src/tools.rs). The Tauri setup callback
// initializes TOOLS_DIR_OVERRIDE; every code path that needs ffmpeg /
// ffprobe / yt-dlp reads from there, and every Python sidecar spawn
// propagates the resolved path through the ULTIMATE_AMV_TOOLS_DIR env var
// so backend/clip_cli.py's add_dll_directory call (and the matching probe
// in backend/amv_audio/setup.py:_nelux_importable) point at the right
// place.
pub(crate) static TOOLS_DIR_OVERRIDE: OnceLock<PathBuf> = OnceLock::new();

pub(crate) fn app_root() -> Result<PathBuf, String> {
    let cwd = std::env::current_dir().map_err(|error| error.to_string())?;
    if cwd.file_name().and_then(|name| name.to_str()) == Some("src-tauri") {
        return cwd
            .parent()
            .map(Path::to_path_buf)
            .ok_or_else(|| "Could not resolve project root".to_string());
    }
    if cwd.join("backend").is_dir() && cwd.join("python").is_dir() {
        return Ok(cwd);
    }

    if let Some(exe_dir) = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(Path::to_path_buf))
    {
        if exe_dir.join("backend").is_dir() {
            return Ok(exe_dir);
        }
    }
    Ok(cwd)
}

fn python_exe(root: &Path) -> PathBuf {
    root.join("python").join("python.exe")
}

/// Every Python-backed feature shells out to the bundled interpreter. When it
/// is missing, the OS only offers "The system cannot find the file specified",
/// which names nothing and leaves the user with a Retry button that can never
/// succeed. Check first and say which file is gone and how to get it back.
///
/// Realistic ways a user ends up here: antivirus quarantining python.exe (a
/// common false positive for embedded runtimes), an install or update that did
/// not finish, or someone cleaning out the install folder.
pub(crate) fn python_exe_checked(root: &Path) -> Result<PathBuf, String> {
    let exe = python_exe(root);
    if exe.is_file() {
        return Ok(exe);
    }
    log_error(
        "python.missing",
        "Bundled Python interpreter is missing",
        json!({ "path": exe.display().to_string() }),
    );
    Err(format!(
        "Ultimate AMV cannot find its own copy of Python. It should be at {}, \
         but that file is not there. Antivirus software removing it, or an \
         install or update that did not finish, are the usual causes. \
         Reinstalling Ultimate AMV will put it back.",
        exe.display()
    ))
}

pub(crate) fn tools_dir_path(root: &Path) -> PathBuf {
    if let Some(dir) = TOOLS_DIR_OVERRIDE.get() {
        return dir.clone();
    }
    if let Ok(env_dir) = std::env::var("ULTIMATE_AMV_TOOLS_DIR") {
        return PathBuf::from(env_dir);
    }
    // Dev fallback only : when running from a checkout that still has a
    // local tools/ tree for legacy reasons, this lets `cargo run` work
    // before the gate has populated app_local_data_dir/tools/.
    root.join("tools")
}

pub(crate) fn find_tool(root: &Path, name: &str) -> PathBuf {
    tools_dir_path(root).join(format!("{name}.exe"))
}

/// One id per app launch (process id plus start time). Sidecars use it to
/// remember something until the app restarts: a failed graphics card runtime
/// download is not retried by every job of the same session.
pub(crate) fn app_session_id() -> &'static str {
    static SESSION: OnceLock<String> = OnceLock::new();
    SESSION.get_or_init(|| {
        let started = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|elapsed| elapsed.as_millis())
            .unwrap_or(0);
        format!("{}-{started}", std::process::id())
    })
}

pub(crate) fn python_sidecar_env() -> Vec<(&'static str, std::ffi::OsString)> {
    let mut env: Vec<(&'static str, std::ffi::OsString)> =
        vec![("ULTIMATE_AMV_STATE_DIR", crate::app_state_dir().into_os_string())];
    env.push(("ULTIMATE_AMV_APP_SESSION", app_session_id().into()));
    if let Some(dir) = TOOLS_DIR_OVERRIDE.get() {
        env.push(("ULTIMATE_AMV_TOOLS_DIR", dir.clone().into_os_string()));
    }
    env.push(("PYTHONIOENCODING", "utf-8".into()));
    env.push(("PYTHONUTF8", "1".into()));
    env
}

pub(crate) fn apply_python_env(command: &mut Command) {
    for (key, value) in python_sidecar_env() {
        command.env(key, value);
    }
}

pub(crate) fn apply_python_env_async(command: &mut AsyncCommand) {
    for (key, value) in python_sidecar_env() {
        command.env(key, value);
    }
}

pub(crate) fn cmd(program: impl AsRef<std::ffi::OsStr>) -> Command {
    let mut c = Command::new(program);
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        c.creation_flags(0x0800_0000);
    }
    c
}

pub(crate) fn store_child_pid(slot: &OnceLock<Mutex<Option<u32>>>, pid: u32) {
    if let Ok(mut g) = slot.get_or_init(|| Mutex::new(None)).lock() {
        *g = Some(pid);
    }
}

pub(crate) fn clear_child_pid(slot: &OnceLock<Mutex<Option<u32>>>) {
    if let Some(m) = slot.get() {
        if let Ok(mut g) = m.lock() {
            *g = None;
        }
    }
}

pub(crate) fn kill_child_pid(slot: &OnceLock<Mutex<Option<u32>>>) {
    let Some(m) = slot.get() else { return };
    let Ok(g) = m.lock() else { return };
    if let Some(pid) = *g {
        let _ = cmd("taskkill")
            .args(["/F", "/T", "/PID", &pid.to_string()])
            .output();
    }
}

pub(crate) fn audio_cli_path(root: &Path) -> PathBuf {
    root.join("backend").join("audio_cli.py")
}

pub(crate) fn clip_cli_path(root: &Path) -> PathBuf {
    root.join("backend").join("clip_cli.py")
}

pub(crate) fn bgremove_cli_path(root: &Path) -> PathBuf {
    root.join("backend").join("bgremove_cli.py")
}

pub(crate) fn interpolate_cli_path(root: &Path) -> PathBuf {
    root.join("backend").join("interpolate_cli.py")
}

pub(crate) fn deadframe_cli_path(root: &Path) -> PathBuf {
    root.join("backend").join("deadframe_cli.py")
}

/// Returns a copy of the bridge `args` safe to write to the on-disk log.
/// `set-config <key> <value>` carries a secret value when `<key>` is sensitive
/// (e.g. `tsukyio_api_key`), so mask that argument before it reaches the log
/// file users routinely share for debugging. All other commands log verbatim.
fn redacted_cli_args(args: &[&str]) -> Vec<String> {
    if args.first().copied() == Some("set-config") {
        if let [cmd, key, value, rest @ ..] = args {
            let mut out = vec![cmd.to_string(), key.to_string()];
            out.push(crate::config::redact_config_value(key, value));
            out.extend(rest.iter().map(|a| a.to_string()));
            return out;
        }
    }
    args.iter().map(|a| a.to_string()).collect()
}

/// `set-config` / `config` print the full config payload (which includes the
/// secret Tsukyio key) on stdout. Never echo that payload into the log on
/// failure; collapse it to a placeholder instead.
fn redact_bridge_stdout(args: &[&str], stdout: &str) -> String {
    match args.first().copied() {
        Some("set-config") | Some("config") => "<config payload redacted>".to_string(),
        _ => truncate_log_text(stdout),
    }
}

/// A failing Python sidecar's last stdout line is one of its own JSON payloads,
/// e.g. `{"type":"setup-error","message":"..."}`. Every one of those strings
/// ends up on screen as the error the user reads, so hand back the sentence the
/// payload carries instead of the payload itself. Anything that is not JSON
/// with a `message` string (a stderr tail, a bare exit-code line) is already
/// plain text and comes back untouched.
pub(crate) fn bridge_error_text(raw: &str) -> String {
    serde_json::from_str::<Value>(raw)
        .ok()
        .and_then(|value| {
            value
                .get("message")
                .and_then(Value::as_str)
                .map(str::to_string)
        })
        .filter(|message| !message.trim().is_empty())
        .unwrap_or_else(|| raw.to_string())
}

pub(crate) fn run_audio_cli(args: &[&str]) -> Result<String, String> {
    let root = app_root()?;
    let log_args = redacted_cli_args(args);
    if args.first().copied() != Some("logs") {
        log_info(
            "audio.bridge.start",
            "Starting audio bridge command",
            json!({ "args": log_args }),
        );
    }
    let mut command = cmd(python_exe_checked(&root)?);
    command
        .arg("-I")
        .arg(audio_cli_path(&root))
        .args(args)
        .current_dir(&root);
    apply_python_env(&mut command);
    let output = command
        .output()
        .map_err(|error| format!("Could not start Python audio bridge: {error}"))?;

    let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
    let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
    if output.status.success() {
        if args.first().copied() != Some("logs") {
            log_info(
                "audio.bridge.complete",
                "Audio bridge command completed",
                json!({ "args": log_args }),
            );
        }
        Ok(stdout)
    } else if !stdout.is_empty() {
        log_error(
            "audio.bridge.error",
            "Audio bridge command failed",
            json!({
                "args": log_args,
                "code": output.status.code(),
                "stdout": redact_bridge_stdout(args, &stdout),
                "stderr": truncate_log_text(&stderr),
            }),
        );
        Err(stdout)
    } else {
        log_error(
            "audio.bridge.error",
            "Audio bridge command failed",
            json!({
                "args": log_args,
                "code": output.status.code(),
                "stderr": truncate_log_text(&stderr),
            }),
        );
        Err(stderr)
    }
}

pub(crate) fn run_bgremove_cli(args: &[&str]) -> Result<String, String> {
    let root = app_root()?;
    log_info(
        "bgremove.bridge.start",
        "Starting background removal bridge command",
        json!({ "args": args }),
    );
    let mut command = cmd(python_exe_checked(&root)?);
    command
        .arg("-I")
        .arg(bgremove_cli_path(&root))
        .args(args)
        .current_dir(&root);
    apply_python_env(&mut command);
    let output = command
        .output()
        .map_err(|error| format!("Could not start Python background removal bridge: {error}"))?;

    let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
    let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
    if output.status.success() {
        log_info(
            "bgremove.bridge.complete",
            "Background removal bridge command completed",
            json!({ "args": args }),
        );
        Ok(stdout)
    } else if !stdout.is_empty() {
        log_error(
            "bgremove.bridge.error",
            "Background removal bridge command failed",
            json!({
                "args": args,
                "code": output.status.code(),
                "stdout": truncate_log_text(&stdout),
                "stderr": truncate_log_text(&stderr),
            }),
        );
        Err(stdout)
    } else {
        log_error(
            "bgremove.bridge.error",
            "Background removal bridge command failed",
            json!({
                "args": args,
                "code": output.status.code(),
                "stderr": truncate_log_text(&stderr),
            }),
        );
        Err(stderr)
    }
}

pub(crate) fn run_interpolate_cli(args: &[&str]) -> Result<String, String> {
    let root = app_root()?;
    log_info(
        "interpolate.bridge.start",
        "Starting frame interpolation bridge command",
        json!({ "args": args }),
    );
    let mut command = cmd(python_exe_checked(&root)?);
    command
        .arg("-I")
        .arg(interpolate_cli_path(&root))
        .args(args)
        .current_dir(&root);
    apply_python_env(&mut command);
    let output = command
        .output()
        .map_err(|error| format!("Could not start Python frame interpolation bridge: {error}"))?;

    let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
    let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
    if output.status.success() {
        log_info(
            "interpolate.bridge.complete",
            "Frame interpolation bridge command completed",
            json!({ "args": args }),
        );
        Ok(stdout)
    } else if !stdout.is_empty() {
        log_error(
            "interpolate.bridge.error",
            "Frame interpolation bridge command failed",
            json!({
                "args": args,
                "code": output.status.code(),
                "stdout": truncate_log_text(&stdout),
                "stderr": truncate_log_text(&stderr),
            }),
        );
        Err(stdout)
    } else {
        log_error(
            "interpolate.bridge.error",
            "Frame interpolation bridge command failed",
            json!({
                "args": args,
                "code": output.status.code(),
                "stderr": truncate_log_text(&stderr),
            }),
        );
        Err(stderr)
    }
}

/// One-shot capture-output bridge for the cheap dead-frame queries. Only
/// `analyze` uses it; `preview` and `export` stream progress and go through
/// deadframe_cmds::run_streaming_deadframe_cli instead.
pub(crate) fn run_deadframe_cli(args: &[&str]) -> Result<String, String> {
    let root = app_root()?;
    log_info(
        "deadframe.bridge.start",
        "Starting dead-frame removal bridge command",
        json!({ "args": args }),
    );
    let mut command = cmd(python_exe_checked(&root)?);
    command
        .arg("-I")
        .arg(deadframe_cli_path(&root))
        .args(args)
        .current_dir(&root);
    apply_python_env(&mut command);
    let output = command
        .output()
        .map_err(|error| format!("Could not start Python dead-frame removal bridge: {error}"))?;

    let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
    let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
    if output.status.success() {
        log_info(
            "deadframe.bridge.complete",
            "Dead-frame removal bridge command completed",
            json!({ "args": args }),
        );
        Ok(stdout)
    } else if !stdout.is_empty() {
        log_error(
            "deadframe.bridge.error",
            "Dead-frame removal bridge command failed",
            json!({
                "args": args,
                "code": output.status.code(),
                "stdout": truncate_log_text(&stdout),
                "stderr": truncate_log_text(&stderr),
            }),
        );
        Err(stdout)
    } else {
        log_error(
            "deadframe.bridge.error",
            "Dead-frame removal bridge command failed",
            json!({
                "args": args,
                "code": output.status.code(),
                "stderr": truncate_log_text(&stderr),
            }),
        );
        Err(stderr)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_sidecar_gets_the_same_app_session_id() {
        let session = |env: Vec<(&'static str, std::ffi::OsString)>| {
            env.into_iter().find(|(key, _)| *key == "ULTIMATE_AMV_APP_SESSION").map(|(_, value)| value)
        };
        let first = session(python_sidecar_env()).expect("session id passed to sidecars");
        assert!(!first.is_empty());
        assert_eq!(session(python_sidecar_env()), Some(first));
    }

    #[test]
    fn setup_error_payloads_reach_the_user_as_a_sentence() {
        assert_eq!(
            bridge_error_text(
                r#"{"type":"setup-error","message":"argument of type 'NoneType' is not iterable"}"#
            ),
            "argument of type 'NoneType' is not iterable"
        );
    }

    #[test]
    fn non_json_failures_are_passed_through_untouched() {
        assert_eq!(
            bridge_error_text("Python process exited with code 1"),
            "Python process exited with code 1"
        );
        let tail = "Traceback (most recent call last):\n  File \"setup.py\"";
        assert_eq!(bridge_error_text(tail), tail);
    }

    #[test]
    fn json_without_a_usable_message_keeps_the_raw_line() {
        // Better a raw line than an empty red box with nothing in it.
        assert_eq!(
            bridge_error_text(r#"{"type":"setup-error","code":3}"#),
            r#"{"type":"setup-error","code":3}"#
        );
        assert_eq!(
            bridge_error_text(r#"{"type":"setup-error","message":"   "}"#),
            r#"{"type":"setup-error","message":"   "}"#
        );
    }

    #[test]
    fn missing_python_names_the_file_and_the_way_out() {
        let root = tempfile::tempdir().unwrap();
        let error = python_exe_checked(root.path()).unwrap_err();
        assert!(error.contains("python.exe"), "must name the missing file: {error}");
        assert!(
            error.to_lowercase().contains("reinstall"),
            "must tell the user what to do: {error}"
        );
        // The bare OS text is what this replaces; it must not leak through.
        assert!(!error.contains("os error"), "raw OS error leaked: {error}");
    }

    #[test]
    fn present_python_is_returned_unchanged() {
        let root = tempfile::tempdir().unwrap();
        let dir = root.path().join("python");
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("python.exe"), b"").unwrap();
        assert_eq!(python_exe_checked(root.path()).unwrap(), dir.join("python.exe"));
    }

    #[test]
    fn a_python_directory_does_not_count_as_the_interpreter() {
        let root = tempfile::tempdir().unwrap();
        // A folder named python.exe would satisfy a plain "does this path
        // exist" check and then fail at spawn time with the opaque error.
        std::fs::create_dir_all(root.path().join("python").join("python.exe")).unwrap();
        assert!(python_exe_checked(root.path()).is_err());
    }

    #[test]
    fn redacted_args_mask_secret_set_config_value() {
        let args = ["set-config", "tsukyio_api_key", "tsk_supersecretvalue"];
        let redacted = redacted_cli_args(&args);
        assert_eq!(redacted, vec!["set-config", "tsukyio_api_key", "tsk_…"]);
        assert!(!redacted.iter().any(|a| a.contains("supersecret")));
    }

    #[test]
    fn redacted_args_pass_non_secret_set_config_value() {
        let args = ["set-config", "download_path", "D:/clips"];
        let redacted = redacted_cli_args(&args);
        assert_eq!(redacted, vec!["set-config", "download_path", "D:/clips"]);
    }

    #[test]
    fn redacted_args_leave_other_commands_untouched() {
        let args = ["config"];
        assert_eq!(redacted_cli_args(&args), vec!["config"]);
        let args = ["setup-plan", "gpu"];
        assert_eq!(redacted_cli_args(&args), vec!["setup-plan", "gpu"]);
    }

    #[test]
    fn config_payload_stdout_is_never_echoed() {
        let payload = r#"{"type":"config","tsukyio_api_key":"tsk_supersecretvalue"}"#;
        assert_eq!(
            redact_bridge_stdout(&["set-config", "tsukyio_api_key", "x"], payload),
            "<config payload redacted>"
        );
        assert_eq!(redact_bridge_stdout(&["config"], payload), "<config payload redacted>");
        // Unrelated command stdout is preserved (truncation only).
        assert_eq!(redact_bridge_stdout(&["status"], "ok"), "ok");
    }
}

