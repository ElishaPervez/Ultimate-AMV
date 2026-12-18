import React from "react";
import { convertFileSrc } from "@tauri-apps/api/core";
import { MousePointerClick } from "lucide-react";
import { episodeTag } from "../../lib/episode";
import { fileName } from "../../lib/paths";
import type { CharCharacter, CharHead } from "../../types/charsearch";
import { ScenePlayer } from "../clips/ScenePlayer";
import { MAX_PICTURES } from "./CharacterCards";
import {
  characterScore,
  formatSceneTime,
  isNoFace,
  JUNK_LABELS,
  sceneHeads,
  type CastMember,
  type SceneResult,
} from "./charSearchResults";
import { sceneItem, stillSrc } from "./sceneItem";

const NO_FACE_LABEL = "No face, ignored by Only";

/**
 * The scene's saved stills with every head the scan found boxed. Clicking a
 * head offers "Add to <card>" for each card: its cut-out becomes one more
 * picture on that card. Heads the "Only" switch does not count (too small,
 * unclear, cut off) are hidden unless "Show hidden" is on, then shown greyed
 * with the reason and not offered for adding. Heads with no face visible
 * (backs of heads) stay shown with their own label: "Only" ignores them,
 * but they still match cards and can be added, with a warning.
 */
function SceneHeads({
  result,
  cast,
  threshold,
  cards,
  adding,
  onAddHead,
}: {
  result: SceneResult;
  cast: CastMember[] | null;
  threshold: number;
  cards: CharCharacter[];
  adding: string | null;
  /** The head (which still, which head in it, its padded box) goes on that card. */
  onAddHead: (cardId: string, still: string, head: CharHead) => void;
}) {
  const [showHidden, setShowHidden] = React.useState(false);
  const [picked, setPicked] = React.useState<string | null>(null);
  React.useEffect(() => setPicked(null), [result.key]);
  const heads = sceneHeads(result);
  const stills = result.stills;
  if (!heads || !stills || stills.length === 0) {
    return result.status === "scored" ? (
      <p className="charsearch-heads-note">Search again to see each head in this scene and add one to a card.</p>
    ) : null;
  }
  const hiddenCount = heads.filter((head) => head.junk.length > 0).length;
  const headId = (head: CharHead) => `${head.frame}:${head.cutout}`;
  const nameOf = (head: CharHead) => {
    const member = cast?.[head.character];
    return member && head.score >= threshold ? `${member.name} ${head.score.toFixed(2)}` : "Unknown";
  };
  return (
    <section className="charsearch-heads" aria-label="Heads in this scene">
      <div className="charsearch-heads-head">
        <span className="conversion-field-label">Heads</span>
        {hiddenCount > 0 && (
          <label className="charsearch-heads-hidden">
            <input type="checkbox" checked={showHidden} onChange={(event) => setShowHidden(event.currentTarget.checked)} />
            Show hidden ({hiddenCount})
          </label>
        )}
      </div>
      <div className="charsearch-heads-stills">
        {stills.map((still, frame) => {
          const mine = heads.filter((head) => head.frame === frame && head.box && head.size);
          return (
            <figure key={still} className="charsearch-heads-still">
              <img src={convertFileSrc(still)} alt="" draggable={false} />
              {mine.map((head) => {
                const junk = head.junk.length > 0;
                const noFace = isNoFace(head);
                if (junk && !showHidden) return null;
                const [w, h] = head.size!;
                const [x0, y0, x1, y1] = head.box!;
                const style = {
                  left: `${(x0 / w) * 100}%`,
                  top: `${(y0 / h) * 100}%`,
                  width: `${((x1 - x0) / w) * 100}%`,
                  height: `${((y1 - y0) / h) * 100}%`,
                };
                const label = junk ? head.junk.map((reason) => JUNK_LABELS[reason]).join(", ") : nameOf(head);
                const open = picked === headId(head);
                return (
                  <React.Fragment key={headId(head)}>
                    <button
                      type="button"
                      className={`charsearch-head-box${junk ? " is-junk" : ""}${noFace ? " is-noface" : ""}${open ? " is-open" : ""}`}
                      style={style}
                      title={
                        junk
                          ? `Not counted by Only: ${label}`
                          : noFace
                            ? `${NO_FACE_LABEL}. Still matches cards (${label}). Click to add to a card`
                            : `${label}. Click to add to a card`
                      }
                      aria-label={junk ? `Hidden head: ${label}` : noFace ? `Head with no face visible: ${label}` : `Head: ${label}`}
                      disabled={junk}
                      onClick={() => setPicked(open ? null : headId(head))}
                    >
                      {junk && <span className="charsearch-head-reason">{label}</span>}
                      {noFace && <span className="charsearch-head-reason is-noface">No face</span>}
                    </button>
                    {open && head.cropBox && (
                      <div className="charsearch-head-menu" role="menu" style={{ left: style.left, top: `calc(${style.top} + ${style.height})` }}>
                        <span className="charsearch-head-menu-title">{noFace ? `${NO_FACE_LABEL} · ${label}` : label}</span>
                        {noFace && cards.length > 0 && (
                          <span className="charsearch-head-menu-warning">
                            Back views tend to pull in wrong matches. Add one only if the face shots miss this character.
                          </span>
                        )}
                        {cards.length === 0 ? (
                          <span className="charsearch-head-menu-empty">Add a character card first.</span>
                        ) : (
                          cards.map((card, index) => {
                            const full = card.references.length >= MAX_PICTURES;
                            const name = card.name.trim() || `Character ${index + 1}`;
                            return (
                              <button
                                key={card.id}
                                type="button"
                                role="menuitem"
                                disabled={full || adding !== null}
                                title={full ? `${name} already has ${MAX_PICTURES} pictures` : undefined}
                                onClick={() => {
                                  setPicked(null);
                                  onAddHead(card.id, still, head);
                                }}
                              >
                                Add to {name}
                              </button>
                            );
                          })
                        )}
                      </div>
                    )}
                  </React.Fragment>
                );
              })}
            </figure>
          );
        })}
      </div>
    </section>
  );
}

/**
 * The big preview on the right: plays the clicked scene with sound (the same
 * player as Scene Splitter's pop-up, on the padded scene window), with the
 * scene's facts underneath.
 */
export function ScenePreviewPane({
  result,
  episodePath,
  cast,
  threshold,
  active,
  cards,
  adding,
  onAddHead,
}: {
  result: SceneResult | null;
  episodePath: string | null;
  /** The search's characters, to show each one's score in this scene. */
  cast: CastMember[] | null;
  threshold: number;
  active: boolean;
  cards: CharCharacter[];
  /** The card a picture is being added to right now. */
  adding: string | null;
  /** The head (which still, which head in it, its padded box) goes on that card. */
  onAddHead: (cardId: string, still: string, head: CharHead) => void;
}) {
  if (!result || !episodePath) {
    return (
      <section className="charsearch-preview" aria-label="Scene preview">
        <div className="scene-viewer-stage charsearch-preview-empty">
          <MousePointerClick size={22} aria-hidden="true" />
          <span>Click a scene to play it here.</span>
        </div>
      </section>
    );
  }
  const item = sceneItem(result, episodePath);
  const score = typeof result.score === "number" ? result.score : null;
  const length = Math.max(0, result.sourceEnd - result.sourceStart);
  // A Gemini scene has no heads (Gemini answers per scene), and a words
  // search has no characters.
  const fromGemini = result.detail?.route === "gemini";
  const wordsOnly = fromGemini && !(cast && cast.length > 0);
  return (
    <section className="charsearch-preview" aria-label="Scene preview">
      <ScenePlayer key={result.key} clip={item} posterSrc={stillSrc(result)} spaceToggles={active} visible={active} />
      <div className="charsearch-preview-facts">
        <h3>
          {episodeTag(episodePath)} · {formatSceneTime(result.sourceStart)} to {formatSceneTime(result.sourceEnd)}
        </h3>
        <p className="charsearch-preview-file" title={episodePath}>{fileName(episodePath)}</p>
        {cast && cast.length > 0 && (
          <ul className="charsearch-preview-cast" aria-label="Characters in this scene">
            {cast.map((member, index) => {
              const value = characterScore(result, index, cast.length);
              const present = value != null && value >= threshold;
              return (
                <li key={`${index}-${member.name}`} className={`is-${member.role}${present ? " is-present" : ""}`}>
                  <span className="charsearch-cast-name">{member.name}</span>
                  <span className="charsearch-cast-role">{member.role === "include" ? "Include" : "Exclude"}</span>
                  <span className="charsearch-cast-score">
                    {present ? value!.toFixed(2) : "not found"}
                  </span>
                </li>
              );
            })}
          </ul>
        )}
        {!fromGemini && (
          <SceneHeads result={result} cast={cast} threshold={threshold} cards={cards} adding={adding} onAddHead={onAddHead} />
        )}
        <dl>
          <div>
            <dt>Strictness</dt>
            <dd>
              {score == null ? "Not scored" : threshold.toFixed(2)}
              {score != null && (
                <span className="charsearch-fact-note">
                  {wordsOnly ? ` (Gemini's answer is ${score.toFixed(2)})` : " (each character needs this score)"}
                </span>
              )}
            </dd>
          </div>
          <div>
            <dt>Scene</dt>
            <dd>
              {result.sceneIndex + 1}, {length.toFixed(1)} s
            </dd>
          </div>
        </dl>
      </div>
    </section>
  );
}
