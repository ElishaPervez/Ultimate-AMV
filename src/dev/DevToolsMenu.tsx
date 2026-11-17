import React from "react";

/* DEV TOOLS: launcher for the dev-only panels. Lives as a small "DEV" tab in
   the empty title bar strip, just left of the window controls, so it never
   covers page controls. Collapsed by default; click to open the list.
   Rendered only when import.meta.env.DEV is true (see App.tsx). */

export interface DevToolsMenuItem {
  label: string;
  onSelect: () => void;
}

const TAB_BTN: React.CSSProperties = {
  height: 22,
  padding: "0 8px",
  border: "1px solid rgba(59, 130, 246, 0.6)",
  borderRadius: 6,
  background: "rgba(59, 130, 246, 0.18)",
  color: "#bfdbfe",
  fontSize: 11,
  fontWeight: 600,
  letterSpacing: 0.5,
  cursor: "pointer",
};

const MENU: React.CSSProperties = {
  position: "absolute",
  top: 28,
  right: 0,
  display: "flex",
  flexDirection: "column",
  gap: 4,
  padding: 6,
  minWidth: 190,
  background: "rgba(10, 12, 16, 0.98)",
  border: "1px solid rgba(255, 255, 255, 0.12)",
  borderRadius: 8,
  boxShadow: "0 8px 24px rgba(0, 0, 0, 0.5)",
};

const MENU_ITEM: React.CSSProperties = {
  textAlign: "left",
  background: "#3b82f6",
  color: "#fff",
  border: "none",
  borderRadius: 6,
  padding: "7px 10px",
  fontSize: 13,
  cursor: "pointer",
};

export function DevToolsMenu({ items }: { items: DevToolsMenuItem[] }) {
  const [open, setOpen] = React.useState(false);
  const rootRef = React.useRef<HTMLDivElement>(null);

  React.useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: PointerEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    window.addEventListener("pointerdown", onPointerDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("pointerdown", onPointerDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  return (
    <div
      ref={rootRef}
      style={{
        position: "fixed",
        top: 6,
        // Title bar window controls are 3 x 46px wide on the right edge.
        right: 146,
        zIndex: 99998,
      }}
    >
      <button
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        title="Developer tools (dev builds only)"
        onClick={() => setOpen((prev) => !prev)}
        style={TAB_BTN}
      >
        DEV {open ? "▴" : "▾"}
      </button>
      {open && (
        <div role="menu" style={MENU}>
          {items.map((item) => (
            <button
              key={item.label}
              type="button"
              role="menuitem"
              onClick={() => {
                setOpen(false);
                item.onSelect();
              }}
              style={MENU_ITEM}
            >
              {item.label}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
