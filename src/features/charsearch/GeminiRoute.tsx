import { TextSearch, X } from "lucide-react";
import type { CharRoute } from "../../types/charsearch";
import type { GeminiJoin, GeminiQuestion } from "./charSearchResults";
import { openSettingsAt } from "../settings/settingsRequest";

/** A Gemini search is a list of questions: character cards (Person A to D,
 * so at most 4) and typed words, at most 6 together; only the first 3
 * pictures of a card are sent (backend gemini_video). */
export const GEMINI_MAX_CHARACTERS = 4;
export const GEMINI_MAX_QUESTIONS = 6;
export const GEMINI_PICTURES_SENT = 3;
export const GEMINI_MAX_WORDS = 200;

const CLEAR_HELP = "Asks Gemini to skip tiny, far-away and partly hidden shots. Finds fewer scenes. Not tested much yet.";
const PRIVACY =
  "Small, low-quality pieces of each ticked episode go to Google with your key. On a free key, Google may use them to improve its products, and people may review them.";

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

/** One typed question of a Gemini search, as a row among the character
 * cards. Enter runs the search. */
export function WordsCard({
  value,
  number,
  autoFocus = false,
  onChange,
  onRemove,
  onSubmit,
}: {
  value: string;
  number: number;
  /** A row just added: the cursor goes straight into it. */
  autoFocus?: boolean;
  onChange: (value: string) => void;
  onRemove: () => void;
  onSubmit: () => void;
}) {
  return (
    <div className="charsearch-card charsearch-words-card" role="listitem">
      <header className="charsearch-card-head">
        <span className="charsearch-words-label">
          <TextSearch size={14} aria-hidden="true" />
          Words
        </span>
        <button
          type="button"
          className="charsearch-card-remove"
          aria-label={`Remove typed question ${number}`}
          title="Remove"
          onClick={onRemove}
        >
          <X size={14} />
        </button>
      </header>
      <textarea
        className="charsearch-words-input"
        value={value}
        rows={2}
        maxLength={GEMINI_MAX_WORDS}
        spellCheck
        autoFocus={autoFocus}
        placeholder="close-up of eyes"
        aria-label={`Typed question ${number}`}
        onChange={(event) => onChange(event.currentTarget.value)}
        onKeyDown={(event) => {
          if (event.key === "Enter" && !event.shiftKey) {
            event.preventDefault();
            onSubmit();
          }
        }}
      />
    </div>
  );
}

/** "Add words": a typed question next to the character cards. */
export function AddWordsButton({ onAdd }: { onAdd: () => void }) {
  return (
    <button type="button" className="charsearch-card-add" onClick={onAdd}>
      <TextSearch size={16} aria-hidden="true" />
      <span>Add words</span>
      <small>what should be on screen, like rain at night</small>
    </button>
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

/**
 * The shown Gemini search's questions as filters, each with its live match
 * count. None picked: every scene that matched any question. Two or more
 * picked: scenes matching all of them (two characters together) or any.
 */
export function GeminiFilters({
  questions,
  counts,
  anyCount,
  picked,
  join,
  onPick,
  onClear,
  onJoin,
}: {
  questions: GeminiQuestion[];
  counts: number[];
  anyCount: number;
  picked: number[];
  join: GeminiJoin;
  onPick: (index: number) => void;
  onClear: () => void;
  onJoin: (join: GeminiJoin) => void;
}) {
  return (
    <div className="charsearch-filters" role="group" aria-label="Show scenes that match">
      <button
        type="button"
        className={`clip-cols-tick charsearch-filter${picked.length === 0 ? " is-active" : ""}`}
        aria-pressed={picked.length === 0}
        onClick={onClear}
      >
        All matches ({anyCount})
      </button>
      {questions.map((question, index) => {
        const on = picked.includes(index);
        return (
          <button
            key={`${index}-${question.label}`}
            type="button"
            className={`clip-cols-tick charsearch-filter${on ? " is-active" : ""}`}
            aria-pressed={on}
            title={question.kind === "text" ? `Typed: ${question.label}` : `Character: ${question.label}`}
            onClick={() => onPick(index)}
          >
            {question.kind === "text" && <TextSearch size={13} aria-hidden="true" />}
            <span className="charsearch-filter-label">{question.label}</span> ({counts[index] ?? 0})
          </button>
        );
      })}
      {picked.length >= 2 && (
        <div className="charsearch-role charsearch-join" role="radiogroup" aria-label="Scenes that match">
          {([["all", "All of these"], ["any", "Any of these"]] as const).map(([value, label]) => (
            <button
              key={value}
              type="button"
              role="radio"
              aria-checked={join === value}
              className={join === value ? "is-active" : ""}
              onClick={() => onJoin(value)}
            >
              {label}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
