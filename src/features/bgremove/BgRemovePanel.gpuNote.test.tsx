import React from "react";
import { render, screen } from "@testing-library/react";
import { vi } from "vitest";
import { BgRemovePanel } from "./BgRemovePanel";
import { mockInvoke } from "../../../tests/setup/tauri";

vi.mock("@tauri-apps/plugin-dialog", () => ({ open: vi.fn(), save: vi.fn() }));

// Own file: the panel keeps a settled status for the whole module, so this
// status cannot share a file with the other panel tests.
describe("BgRemovePanel GPU note", () => {
  it("says why an NVIDIA card is not used instead of claiming no card was found", async () => {
    const note =
      'The graphics card files need a repair, so Character Search, BG Remover and vocal separation run on the processor. Open Settings > AI Engine and press "Repair graphics card engine".';
    mockInvoke("bgremove_status", () =>
      JSON.stringify({ type: "status", hardware: { device: "RTX 3060", hasCuda: false, gpuNote: note } }),
    );

    render(<BgRemovePanel mode="video" />);

    expect(await screen.findByText(note)).toBeInTheDocument();
    expect(screen.queryByText(/GPU not detected/)).not.toBeInTheDocument();
  });
});
