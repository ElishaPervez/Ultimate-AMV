import React from "react";
import { AlertTriangle, Info, X } from "lucide-react";

const SHOWN_MS = { info: 6000, error: 10000 } as const;
const FADE_MS = 200;

/**
 * A one-off message that slides in, stays a few seconds and fades away by
 * itself. Pointing at it or tabbing into it holds it on screen; the cross
 * closes it at once. It uses the update notice's look (solid dark surface,
 * thin accent edge) so the app has one toast style. A new message replaces
 * the shown one and restarts its time.
 */
export function Toast({
  message,
  tone = "info",
  onDismiss,
  className = "",
}: {
  /** Nothing to show when null. */
  message: string | null;
  tone?: "info" | "error";
  onDismiss: () => void;
  className?: string;
}) {
  const [leaving, setLeaving] = React.useState(false);
  const [held, setHeld] = React.useState(false);
  const dismissRef = React.useRef(onDismiss);
  dismissRef.current = onDismiss;

  React.useEffect(() => setLeaving(false), [message]);

  React.useEffect(() => {
    if (!message || held || leaving) return undefined;
    const timer = window.setTimeout(() => setLeaving(true), SHOWN_MS[tone]);
    return () => window.clearTimeout(timer);
  }, [message, tone, held, leaving]);

  React.useEffect(() => {
    if (!leaving) return undefined;
    const timer = window.setTimeout(() => dismissRef.current(), FADE_MS);
    return () => window.clearTimeout(timer);
  }, [leaving]);

  if (!message) return null;
  const Icon = tone === "error" ? AlertTriangle : Info;
  return (
    <div
      key={message}
      className={`app-toast is-${tone}${leaving ? " is-leaving" : ""}${className ? ` ${className}` : ""}`}
      role={tone === "error" ? "alert" : "status"}
      onMouseEnter={() => setHeld(true)}
      onMouseLeave={() => setHeld(false)}
      onFocus={() => setHeld(true)}
      onBlur={() => setHeld(false)}
    >
      <Icon size={15} className="app-toast-icon" aria-hidden="true" />
      <span className="app-toast-text">{message}</span>
      <button type="button" className="app-toast-dismiss" aria-label="Dismiss" onClick={() => setLeaving(true)}>
        <X size={13} />
      </button>
    </div>
  );
}
