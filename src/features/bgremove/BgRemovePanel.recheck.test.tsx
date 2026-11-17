import React from "react";
import { act, render, screen, waitFor } from "@testing-library/react";
import { vi } from "vitest";
import { BgRemovePanel } from "./BgRemovePanel";
import { mockInvoke } from "../../../tests/setup/tauri";
import { announceAiEngineChanged } from "../../lib/aiEngineEvents";

vi.mock("@tauri-apps/plugin-dialog", () => ({ open: vi.fn(), save: vi.fn() }));

// Own file: the panel shares its graphics card check across the whole module.
// The two tests run in order: the first ends with a settled answer (card
// used), which the second relies on.

const NOTE = "The graphics card files need a repair.";
const missed = { type: "status", hardware: { device: "RTX 3060", hasCuda: false, gpuNote: NOTE, gpuRecheck: true } };
const used = { type: "status", hardware: { device: "RTX 3060", hasCuda: true, gpuNote: null, gpuRecheck: false } };

function serve(answers: object[]) {
  const calls = { count: 0 };
  mockInvoke("bgremove_status", () => {
    const answer = answers[Math.min(calls.count, answers.length - 1)];
    calls.count += 1;
    return JSON.stringify(answer);
  });
  return calls;
}

const gpuButton = () => screen.getByRole("button", { name: "GPU (CUDA)" });
const cpuButton = () => screen.getByRole("button", { name: "CPU Mode" });

describe("BgRemovePanel graphics card check", () => {
  it("checks again on the next visit after a missed card, and gives the GPU back once it works", async () => {
    const calls = serve([missed, used]);
    const { rerender } = render(<BgRemovePanel mode="video" active />);

    expect(await screen.findByText(NOTE)).toBeInTheDocument();
    expect(gpuButton()).toBeDisabled();
    expect(cpuButton()).toHaveClass("is-active");

    rerender(<BgRemovePanel mode="video" active={false} />);
    rerender(<BgRemovePanel mode="video" active />);

    await waitFor(() => expect(gpuButton()).not.toBeDisabled());
    expect(calls.count).toBe(2);
    expect(gpuButton()).toHaveClass("is-active");
    expect(screen.queryByText(NOTE)).not.toBeInTheDocument();
  });

  it("keeps a settled answer, but checks again after the engine is repaired", async () => {
    const calls = serve([missed]);
    const { rerender } = render(<BgRemovePanel mode="video" active />);

    // The settled answer from before is reused: no new check on a visit.
    await waitFor(() => expect(gpuButton()).not.toBeDisabled());
    rerender(<BgRemovePanel mode="video" active={false} />);
    rerender(<BgRemovePanel mode="video" active />);
    expect(calls.count).toBe(0);

    act(() => announceAiEngineChanged());

    expect(await screen.findByText(NOTE)).toBeInTheDocument();
    expect(calls.count).toBe(1);
    expect(gpuButton()).toBeDisabled();
  });
});
