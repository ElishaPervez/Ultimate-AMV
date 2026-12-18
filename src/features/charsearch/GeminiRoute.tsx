import type { CharGeminiKind, CharRoute } from "../../types/charsearch";
import { openSettingsAt } from "../settings/settingsRequest";

/** A Gemini photo search takes fewer cards and pictures than On this PC
 * (backend gemini_video.MAX_CHARACTERS / MAX_PICTURES). */
export const GEMINI_MAX_CHARACTERS = 4;
export const GEMINI_PICTURES_SENT = 3;
export const GEMINI_MAX_WORDS = 200;

const CLEAR_HELP = "Asks Gemini to skip tiny, far-away and partly hidden shots. New, not tested much yet.";
const PRIVACY =
  "Small, low-quality pieces of each episode go to Google with your key. On a free key, Google may use them to improve its products, and people may review them.";

/** Opens Settings, App Settings, at the Character Search group. */
export function openGeminiSettings() {
  openSettingsAt("features", "charsearch-gemini");
}

/** On this PC / Gemini (your key): where the next search runs. */
export function RouteSwitch({ route, onRoute }: { route: CharRoute; onRoute: (route: CharRoute) => void }) {
  return (
    <div className="conversion-segment charsearch-route" role="radiogroup" aria-label="Search with">
      {([["local", "On this PC"], ["gemini", "Gemini (your key)"]] as const).map(([value, label]) => (
        <button
          key={value}
          type="button"
          role="radio"
          aria-checked={route === value}
          className={route === value ? "is-active" : ""}
          onClick={() => onRoute(value)}
        >
          {label}
        </button>
      ))}
    </div>
  );
}

/** Photo (the character cards) / Words (typed). */
export function KindSwitch({ kind, onKind }: { kind: CharGeminiKind; onKind: (kind: CharGeminiKind) => void }) {
  return (
    <div className="charsearch-role charsearch-kind" role="radiogroup" aria-label="Look for">
      {([["photo", "Photo"], ["text", "Words"]] as const).map(([value, label]) => (
        <button
          key={value}
          type="button"
          role="radio"
          aria-checked={kind === value}
          className={kind === value ? "is-active" : ""}
          onClick={() => onKind(value)}
        >
          {label}
        </button>
      ))}
    </div>
  );
}

/** The words of a Gemini words search. Enter runs the search. */
export function WordsBox({
  value,
  onChange,
  onSubmit,
}: {
  value: string;
  onChange: (value: string) => void;
  onSubmit: () => void;
}) {
  return (
    <div className="charsearch-words">
      <textarea
        className="charsearch-words-input"
        value={value}
        rows={3}
        maxLength={GEMINI_MAX_WORDS}
        spellCheck
        placeholder="close-up of eyes"
        aria-label="What to look for"
        onChange={(event) => onChange(event.currentTarget.value)}
        onKeyDown={(event) => {
          if (event.key === "Enter" && !event.shiftKey) {
            event.preventDefault();
            onSubmit();
          }
        }}
      />
      <p className="charsearch-refs-note">
        Say what should be on screen, in a few words. For example: rain at night, two people holding hands, a phone screen.
      </p>
    </div>
  );
}

/** Above the Search button on the Gemini route: the missing key, "Clear
 * shots only" and what is sent to Google. */
export function GeminiFoot({
  keySaved,
  clearShots,
  onClearShots,
}: {
  keySaved: boolean;
  clearShots: boolean;
  onClearShots: (value: boolean) => void;
}) {
  return (
    <>
      {!keySaved && (
        <p className="charsearch-refs-problem charsearch-gemini-key">
          No Gemini key saved yet.{" "}
          <button type="button" className="charsearch-text-btn" onClick={openGeminiSettings}>
            Add it in Settings
          </button>
        </p>
      )}
      <div className="charsearch-only charsearch-clear-shots">
        <div className="charsearch-only-text" title={CLEAR_HELP}>
          <span>Clear shots only</span>
          <small className="charsearch-only-help">{CLEAR_HELP}</small>
        </div>
        <button
          type="button"
          className="settings-toggle-switch spring-motion"
          role="switch"
          aria-checked={clearShots}
          aria-label="Clear shots only"
          data-on={clearShots ? "true" : "false"}
          onClick={() => onClearShots(!clearShots)}
        >
          <span className="settings-toggle-track" aria-hidden="true">
            <span className="settings-toggle-track-on">ON</span>
            <span className="settings-toggle-track-off">OFF</span>
            <span className="settings-toggle-knob" />
          </span>
        </button>
      </div>
      <p className="charsearch-gemini-privacy">{PRIVACY}</p>
    </>
  );
}
