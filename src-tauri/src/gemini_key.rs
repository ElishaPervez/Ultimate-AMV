//! Character Search's Gemini route: the user's own Gemini API key and plan.
//!
//! - The key lives in Windows Credential Manager (a generic credential for
//!   this PC only, never roamed), never in a file and never in a log. The
//!   only place it goes is the environment of the one job that needs it
//!   (`ULTIMATE_AMV_GEMINI_KEY`); every other Character Search job has it,
//!   and any key the user set up for other tools, removed from its environment.
//! - The plan ("free" / "paid") is a small file next to the saved searches.
//!   It only changes how fast our own pacing lets requests go.

use std::{fs, path::PathBuf, sync::Mutex};

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::{app_state_dir, log_info};

/// The variable a Gemini job reads its key from (backend gemini_api.KEY_ENV).
pub(crate) const KEY_ENV: &str = "ULTIMATE_AMV_GEMINI_KEY";
/// Names a key can arrive under from the user's own environment. All are
/// removed from every Character Search job; only a Gemini job gets KEY_ENV back.
pub(crate) const INHERITED_KEY_ENVS: [&str; 3] = [KEY_ENV, "GEMINI_API_KEY", "GOOGLE_API_KEY"];

const CREDENTIAL_TARGET: &str = "UltimateAMV/CharacterSearch/GeminiApiKey";
const SETTINGS_FILE: &str = "gemini.json";
const MAX_KEY_LENGTH: usize = 256;

/// Whether a key is saved, read once from Credential Manager and kept.
static KEY_SAVED: Mutex<Option<bool>> = Mutex::new(None);
/// The plan, read once from its file and kept (the page's state asks often).
static TIER: Mutex<Option<&'static str>> = Mutex::new(None);

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", default)]
struct GeminiSettings {
    tier: String,
}

fn settings_file() -> PathBuf {
    app_state_dir().join("character_searches").join(SETTINGS_FILE)
}

fn read_settings() -> GeminiSettings {
    fs::read_to_string(settings_file()).ok().and_then(|text| serde_json::from_str(&text).ok()).unwrap_or_default()
}

/// "paid" or "free" (the default: the safe pace).
pub(crate) fn tier() -> &'static str {
    if let Ok(mut guard) = TIER.lock() {
        return *guard.get_or_insert_with(|| if read_settings().tier == "paid" { "paid" } else { "free" });
    }
    "free"
}

/// A pasted key, trimmed; refused when it cannot be a key (spaces inside,
/// far too long), so a whole pasted sentence is never stored.
pub(crate) fn clean_key(text: &str) -> Result<String, String> {
    let key = text.trim();
    if key.is_empty() {
        return Err("Paste your Gemini key first.".to_string());
    }
    if key.len() > MAX_KEY_LENGTH || key.chars().any(|c| c.is_whitespace() || c.is_control() || !c.is_ascii()) {
        return Err("That does not look like a Gemini key. Copy it again from Google AI Studio.".to_string());
    }
    Ok(key.to_string())
}

fn set_saved(saved: bool) {
    if let Ok(mut guard) = KEY_SAVED.lock() {
        *guard = Some(saved);
    }
}

pub(crate) fn key_saved() -> bool {
    if let Ok(guard) = KEY_SAVED.lock() {
        if let Some(saved) = *guard {
            return saved;
        }
    }
    let saved = read_key().is_some();
    set_saved(saved);
    saved
}

/// What the page shows: whether a key is saved (never the key) and the plan.
pub(crate) fn summary() -> Value {
    json!({ "keySaved": key_saved(), "tier": tier() })
}

#[cfg(windows)]
fn wide(text: &str) -> Vec<u16> {
    text.encode_utf16().chain(std::iter::once(0)).collect()
}

/// The saved key, or None.
#[cfg(windows)]
pub(crate) fn read_key() -> Option<String> {
    use windows::core::PCWSTR;
    use windows::Win32::Security::Credentials::{CredFree, CredReadW, CREDENTIALW, CRED_TYPE_GENERIC};

    let target = wide(CREDENTIAL_TARGET);
    let mut credential: *mut CREDENTIALW = std::ptr::null_mut();
    // SAFETY: the target is a NUL-terminated UTF-16 string that outlives the
    // call; on success Windows hands back one allocation, read here and then
    // released with CredFree.
    unsafe {
        CredReadW(PCWSTR(target.as_ptr()), CRED_TYPE_GENERIC, None, &mut credential).ok()?;
        if credential.is_null() {
            return None;
        }
        let blob = (*credential).CredentialBlob;
        let size = (*credential).CredentialBlobSize as usize;
        let key = if blob.is_null() || size == 0 {
            None
        } else {
            String::from_utf8(std::slice::from_raw_parts(blob, size).to_vec()).ok()
        };
        CredFree(credential as *const core::ffi::c_void);
        key.filter(|k| !k.trim().is_empty())
    }
}

#[cfg(windows)]
fn write_key(key: &str) -> Result<(), String> {
    use windows::core::PWSTR;
    use windows::Win32::Security::Credentials::{CredWriteW, CREDENTIALW, CRED_PERSIST_LOCAL_MACHINE, CRED_TYPE_GENERIC};

    let mut target = wide(CREDENTIAL_TARGET);
    let mut user = wide("Ultimate AMV");
    let mut blob = key.as_bytes().to_vec();
    let credential = CREDENTIALW {
        Type: CRED_TYPE_GENERIC,
        TargetName: PWSTR(target.as_mut_ptr()),
        UserName: PWSTR(user.as_mut_ptr()),
        CredentialBlobSize: blob.len() as u32,
        CredentialBlob: blob.as_mut_ptr(),
        Persist: CRED_PERSIST_LOCAL_MACHINE,
        ..Default::default()
    };
    // SAFETY: every pointer in `credential` points into a buffer above that
    // lives until the call returns; Windows copies what it keeps.
    let result = unsafe { CredWriteW(&credential, 0) };
    blob.iter_mut().for_each(|b| *b = 0);
    result.map_err(|e| format!("Windows did not save the key: {}", e.message()))
}

#[cfg(windows)]
fn delete_key() -> Result<(), String> {
    use windows::core::PCWSTR;
    use windows::Win32::Foundation::ERROR_NOT_FOUND;
    use windows::Win32::Security::Credentials::{CredDeleteW, CRED_TYPE_GENERIC};

    let target = wide(CREDENTIAL_TARGET);
    // SAFETY: the target is a NUL-terminated UTF-16 string that outlives the call.
    match unsafe { CredDeleteW(PCWSTR(target.as_ptr()), CRED_TYPE_GENERIC, None) } {
        Ok(()) => Ok(()),
        Err(error) if error.code() == ERROR_NOT_FOUND.to_hresult() => Ok(()),
        Err(error) => Err(format!("Windows did not remove the key: {}", error.message())),
    }
}

#[cfg(not(windows))]
pub(crate) fn read_key() -> Option<String> {
    None
}

#[cfg(not(windows))]
fn write_key(_key: &str) -> Result<(), String> {
    Err("Saving a Gemini key needs Windows.".to_string())
}

#[cfg(not(windows))]
fn delete_key() -> Result<(), String> {
    Ok(())
}

// -- commands -------------------------------------------------------------------

#[tauri::command]
pub(crate) fn charsearch_gemini_settings() -> Value {
    summary()
}

/// Saves the pasted key in Credential Manager (replacing any saved one).
#[tauri::command]
pub(crate) fn charsearch_gemini_save_key(key: String) -> Result<Value, String> {
    let key = clean_key(&key)?;
    write_key(&key)?;
    set_saved(true);
    log_info("charsearch.gemini.key", "Gemini key saved in Windows Credential Manager", json!({ "length": key.len() }));
    Ok(summary())
}

/// Removes the saved key. A Gemini search at work stops: it was handed the key
/// when it started.
#[tauri::command]
pub(crate) fn charsearch_gemini_remove_key(app: tauri::AppHandle) -> Result<Value, String> {
    delete_key()?;
    set_saved(false);
    log_info("charsearch.gemini.key", "Gemini key removed", Value::Null);
    crate::charsearch_cmds::stop_gemini_search_without_key(&app);
    Ok(summary())
}

#[tauri::command]
pub(crate) fn charsearch_gemini_set_tier(tier: String) -> Result<Value, String> {
    let tier = if tier == "paid" { "paid" } else { "free" };
    let path = settings_file();
    if let Some(folder) = path.parent() {
        fs::create_dir_all(folder).map_err(|e| format!("Could not save the plan: {e}"))?;
    }
    let text = serde_json::to_string_pretty(&GeminiSettings { tier: tier.to_string() }).map_err(|e| e.to_string())?;
    fs::write(&path, text).map_err(|e| format!("Could not save the plan: {e}"))?;
    if let Ok(mut guard) = TIER.lock() {
        *guard = Some(tier);
    }
    Ok(summary())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_pasted_key_is_trimmed_and_a_sentence_is_refused() {
        assert_eq!(clean_key("  AIzaSyExample_key-123 \n").unwrap(), "AIzaSyExample_key-123");
        assert!(clean_key("   ").is_err());
        assert!(clean_key("my key is AIzaSy123").is_err());
        assert!(clean_key(&"a".repeat(MAX_KEY_LENGTH + 1)).is_err());
        assert!(clean_key("AIza\u{e9}").is_err());
    }

    #[test]
    fn every_inherited_key_name_is_listed() {
        assert!(INHERITED_KEY_ENVS.contains(&KEY_ENV));
        assert!(INHERITED_KEY_ENVS.contains(&"GEMINI_API_KEY"));
    }
}
