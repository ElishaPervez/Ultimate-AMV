import React from "react";
import { invoke } from "@tauri-apps/api/core";
import { openUrl } from "@tauri-apps/plugin-opener";
import { ExternalLink, Loader2, ShieldCheck, Trash2 } from "lucide-react";
import { logFrontend, safeLogValue } from "../../lib/log";
import { readBridgeError } from "../../utils/bridge";

const AI_STUDIO_KEYS = "https://aistudio.google.com/apikey";

type GeminiSettings = { keySaved: boolean; tier: "free" | "paid" };
type KeyCheck = { ok: boolean; code: string; message: string };

/**
 * Settings, App Settings, Character Search: the user's own Gemini key for the
 * "Gemini (your key)" search. The key goes straight to Windows Credential
 * Manager through the desktop shell and is never shown again, logged or kept
 * by the page; only "a key is saved" comes back.
 */
export function CharSearchGeminiSettings() {
  const [settings, setSettings] = React.useState<GeminiSettings | null>(null);
  const [draft, setDraft] = React.useState("");
  const [busy, setBusy] = React.useState<"save" | "check" | "remove" | null>(null);
  const [check, setCheck] = React.useState<KeyCheck | null>(null);
  const [problem, setProblem] = React.useState<string | null>(null);

  React.useEffect(() => {
    let live = true;
    invoke<GeminiSettings>("charsearch_gemini_settings")
      .then((value) => live && setSettings(value))
      .catch((cause) => live && setProblem(readBridgeError(cause)));
    return () => {
      live = false;
    };
  }, []);

  async function runCheck() {
    setBusy("check");
    setProblem(null);
    try {
      setCheck(await invoke<KeyCheck>("charsearch_gemini_check_key"));
    } catch (cause) {
      logFrontend("warn", "frontend.settings.geminiCheck.error", "Gemini key check failed", { error: safeLogValue(cause) });
      setCheck(null);
      setProblem(readBridgeError(cause));
    } finally {
      setBusy(null);
    }
  }

  async function save() {
    if (!draft.trim()) return;
    setBusy("save");
    setProblem(null);
    setCheck(null);
    try {
      setSettings(await invoke<GeminiSettings>("charsearch_gemini_save_key", { key: draft }));
      setDraft("");
      // The pages that use it hear about it at once.
      window.dispatchEvent(new CustomEvent("charsearch-gemini-changed"));
    } catch (cause) {
      setProblem(readBridgeError(cause));
      setBusy(null);
      return;
    }
    // Saved: check it right away, so a wrong key shows now, not at the first search.
    await runCheck();
  }

  async function remove() {
    setBusy("remove");
    setProblem(null);
    setCheck(null);
    try {
      setSettings(await invoke<GeminiSettings>("charsearch_gemini_remove_key"));
      window.dispatchEvent(new CustomEvent("charsearch-gemini-changed"));
    } catch (cause) {
      setProblem(readBridgeError(cause));
    } finally {
      setBusy(null);
    }
  }

  async function changeTier(tier: "free" | "paid") {
    try {
      setSettings(await invoke<GeminiSettings>("charsearch_gemini_set_tier", { tier }));
    } catch (cause) {
      setProblem(readBridgeError(cause));
    }
  }

  const saved = Boolean(settings?.keySaved);
  return (
    <div className="settings-group glass settings-gemini" id="settings-charsearch-gemini">
      <div className="settings-group-header">Character Search</div>
      <div className="setting-row">
        <div className="setting-info" style={{ flex: 1, minWidth: 0 }}>
          <span className="setting-label">Gemini key</span>
          <span className="setting-desc">
            For the Gemini (your key) search. Kept in Windows Credential Manager on this PC and sent only to Google.
          </span>
        </div>
        <div className="deps-badge">
          <span className={saved ? "deps-badge-ready" : "deps-badge-missing"}>{saved ? "Saved" : "Not set"}</span>
        </div>
      </div>
      <div className="settings-download-path-row">
        <input
          type="password"
          className="settings-path-input settings-gemini-key-input"
          value={draft}
          placeholder={saved ? "Paste a new key to replace the saved one" : "Paste your Gemini key"}
          spellCheck={false}
          autoComplete="off"
          aria-label="Gemini key"
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter") void save();
          }}
        />
        <button
          type="button"
          className="settings-path-browse-btn spring-motion"
          disabled={!draft.trim() || busy !== null}
          onClick={() => void save()}
        >
          {busy === "save" ? "Saving" : "Save key"}
        </button>
      </div>
      <div className="settings-gemini-actions">
        <button
          type="button"
          className="settings-path-browse-btn spring-motion"
          disabled={!saved || busy !== null}
          onClick={() => void runCheck()}
        >
          {busy === "check" ? <Loader2 size={13} className="audio-spin" aria-hidden="true" /> : <ShieldCheck size={13} aria-hidden="true" />}
          {busy === "check" ? "Checking" : "Check key"}
        </button>
        <button
          type="button"
          className="settings-path-browse-btn spring-motion"
          disabled={!saved || busy !== null}
          onClick={() => void remove()}
        >
          <Trash2 size={13} aria-hidden="true" />
          Remove
        </button>
        <button type="button" className="settings-path-browse-btn spring-motion" onClick={() => void openUrl(AI_STUDIO_KEYS)}>
          <ExternalLink size={13} aria-hidden="true" />
          Get a key
        </button>
      </div>
      {check && (
        <p className={`settings-gemini-check ${check.ok ? "is-ok" : "is-error"}`} role="status">
          {check.message}
        </p>
      )}
      {problem && <p className="settings-gemini-check is-error" role="alert">{problem}</p>}
      {!saved && (
        <ol className="settings-gemini-steps">
          <li>Press Get a key. Google AI Studio opens in your browser.</li>
          <li>Sign in with a Google account.</li>
          <li>Press Create API key, then copy the key.</li>
          <li>Paste it above and press Save key. The app checks it right away.</li>
        </ol>
      )}
      <div className="setting-row">
        <div className="setting-info" style={{ flex: 1, minWidth: 0 }}>
          <span className="setting-label">Plan</span>
          <span className="setting-desc">
            Free keys are paced to stay under Google's per-minute limit, about 4 minutes per episode. Pick Paid when
            billing is on for the key's project: searches run faster and Google bills the project.
          </span>
        </div>
        <div className="settings-segment" role="radiogroup" aria-label="Gemini plan">
          {([["free", "Free"], ["paid", "Paid"]] as const).map(([value, label]) => {
            const active = (settings?.tier ?? "free") === value;
            return (
              <button
                key={value}
                type="button"
                role="radio"
                aria-checked={active}
                className={active ? "is-active" : ""}
                disabled={!settings}
                onClick={() => void changeTier(value)}
              >
                {label}
              </button>
            );
          })}
        </div>
      </div>
    </div>
  );
}
