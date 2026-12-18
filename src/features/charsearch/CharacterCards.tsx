import type React from "react";
import { convertFileSrc } from "@tauri-apps/api/core";
import { ImagePlus, Loader2, Search, UserPlus, X } from "lucide-react";
import type { CharCharacter, CharRole } from "../../types/charsearch";

/** Pictures per character card (the search job takes up to 10 per character). */
export const MAX_PICTURES = 10;
/** Character cards per search. */
export const MAX_CHARACTERS = 10;

/**
 * The Characters pane in the right column, under the preview: one card per
 * character in the search, stacked, then "Add character", with the Search
 * button kept at the pane's foot while the cards scroll. Each card holds the
 * character's pictures, its name and whether scenes must show it (Include)
 * or must not (Exclude). Clicking a card makes it the paste target: Ctrl+V
 * adds the copied picture to that card only.
 */
export function CharacterCards({
  cards,
  targetId,
  pastingInto,
  refusedPictures,
  problem,
  warning,
  note,
  canSearch,
  searching,
  searchLabel,
  onTarget,
  onRename,
  onNameDone,
  onRole,
  onRemoveCard,
  onRemovePicture,
  onPick,
  onAddCard,
  onSearch,
  title = "Characters",
  route,
  headExtra,
  showRoles = true,
  maxCards = MAX_CHARACTERS,
  extraRows,
  addExtra,
  footExtra,
}: {
  /** The pane's heading ("Characters", or "Questions" on the Gemini route). */
  title?: string;
  /** Where the search runs (On this PC / Gemini), under the heading. */
  route?: React.ReactNode;
  /** Next to the heading, in place of the card count. */
  headExtra?: React.ReactNode;
  /** Include / Exclude on each card (Gemini answers per question: hidden). */
  showRoles?: boolean;
  /** No "Add character" from this many cards on. */
  maxCards?: number;
  /** Rows after the cards (Gemini: the typed questions). */
  extraRows?: React.ReactNode;
  /** After "Add character" (Gemini: Add words). */
  addExtra?: React.ReactNode;
  /** Above the note and the Search button (Gemini: key, Clear shots only, privacy). */
  footExtra?: React.ReactNode;
  cards: CharCharacter[];
  targetId: string | null;
  /** The card a pasted picture is being saved into. */
  pastingInto: string | null;
  /** Pictures the last search left out (no character found in them). */
  refusedPictures: Set<string>;
  /** Why the search did not run. */
  problem: string | null;
  /** What the search ran without. */
  warning: string | null;
  note: string | null;
  canSearch: boolean;
  searching: boolean;
  searchLabel: string;
  onTarget: (id: string) => void;
  onRename: (id: string, name: string) => void;
  /** The name field lost focus (a blank name gets a default back). */
  onNameDone: (id: string) => void;
  onRole: (id: string, role: CharRole) => void;
  onRemoveCard: (id: string) => void;
  onRemovePicture: (id: string, index: number) => void;
  onPick: (id: string) => void;
  onAddCard: () => void;
  onSearch: () => void;
}) {
  return (
    <section className="charsearch-refs" aria-label="Characters to search for">
      <header className="charsearch-refs-head">
        <span className="conversion-field-label">{title}</span>
        {headExtra ?? (cards.length > 0 && <strong>{cards.length}</strong>)}
      </header>
      {route && <div className="charsearch-route-row">{route}</div>}
      <div className="charsearch-cards" role="list">
        {cards.map((card) => {
          const target = card.id === targetId;
          const full = card.references.length >= MAX_PICTURES;
          const label = card.name.trim() || "this character";
          return (
            <div
              key={card.id}
              role="listitem"
              className={`charsearch-card is-${card.role}${target ? " is-target" : ""}`}
              aria-current={target || undefined}
              onClick={() => onTarget(card.id)}
              onFocusCapture={() => onTarget(card.id)}
            >
              <header className="charsearch-card-head">
                <input
                  className="charsearch-card-name"
                  value={card.name}
                  maxLength={40}
                  spellCheck={false}
                  aria-label="Character name"
                  onChange={(event) => onRename(card.id, event.currentTarget.value)}
                  onBlur={() => onNameDone(card.id)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter" || event.key === "Escape") event.currentTarget.blur();
                  }}
                />
                {showRoles && (
                  <div className="charsearch-role" role="radiogroup" aria-label={`Scenes with ${label}`}>
                    {(["include", "exclude"] as const).map((role) => (
                      <button
                        key={role}
                        type="button"
                        role="radio"
                        aria-checked={card.role === role}
                        className={card.role === role ? "is-active" : ""}
                        onClick={() => onRole(card.id, role)}
                      >
                        {role === "include" ? "Include" : "Exclude"}
                      </button>
                    ))}
                  </div>
                )}
                <button
                  type="button"
                  className="charsearch-card-remove"
                  aria-label={`Remove ${label}`}
                  title="Remove character"
                  onClick={(event) => {
                    event.stopPropagation();
                    onRemoveCard(card.id);
                  }}
                >
                  <X size={14} />
                </button>
              </header>
              <div className="charsearch-refs-row">
                {card.references.map((picture, index) => (
                  <figure
                    key={picture}
                    className={`charsearch-ref${refusedPictures.has(picture) ? " is-refused" : ""}`}
                    title={refusedPictures.has(picture) ? `Picture ${index + 1}: no character found, the search leaves it out` : undefined}
                  >
                    <img src={convertFileSrc(picture)} alt={refusedPictures.has(picture) ? `Picture ${index + 1}, no character found` : ""} />
                    <button
                      type="button"
                      className="charsearch-ref-remove"
                      aria-label={`Remove this picture of ${label}`}
                      onClick={(event) => {
                        event.stopPropagation();
                        onRemovePicture(card.id, index);
                      }}
                    >
                      <X size={12} strokeWidth={2.6} />
                    </button>
                  </figure>
                ))}
                {pastingInto === card.id && (
                  <span className="charsearch-ref charsearch-ref-pending" aria-label="Adding the pasted picture">
                    <Loader2 size={16} className="audio-spin" />
                  </span>
                )}
                {!full && (
                  <button
                    type="button"
                    className="charsearch-ref-add"
                    onClick={() => onPick(card.id)}
                    aria-label={`Add a picture of ${label}`}
                  >
                    <ImagePlus size={17} />
                    <span>Add</span>
                  </button>
                )}
              </div>
              {target && (
                <footer className="charsearch-card-foot">
                  <span className="charsearch-card-hint">
                    <kbd>Ctrl</kbd>+<kbd>V</kbd> pastes into this character
                  </span>
                </footer>
              )}
            </div>
          );
        })}
        {extraRows}
        {cards.length < maxCards && (
          <button type="button" className="charsearch-card-add" aria-label="Add character" onClick={onAddCard}>
            <UserPlus size={16} />
            <span>Add character</span>
            {cards.length === 0 && <small>or <kbd>Ctrl</kbd>+<kbd>V</kbd> a picture</small>}
          </button>
        )}
        {addExtra}
      </div>
      <div className="charsearch-refs-action">
        {footExtra}
        {problem ? (
          <p className="charsearch-refs-problem" role="alert">{problem}</p>
        ) : note ? (
          <p className="charsearch-refs-note">{note}</p>
        ) : warning ? (
          <p className="charsearch-refs-warning" role="status">{warning}</p>
        ) : null}
        <button
          type="button"
          className="conversion-run-btn charsearch-search-btn"
          disabled={!canSearch || searching}
          onClick={onSearch}
        >
          {searching ? <Loader2 size={15} className="audio-spin" /> : <Search size={15} />}
          {searchLabel}
        </button>
      </div>
    </section>
  );
}
