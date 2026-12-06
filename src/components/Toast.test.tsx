import { act, fireEvent, render, screen } from "@testing-library/react";
import { Toast } from "./Toast";

describe("Toast", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("fades an info message and closes it by itself", () => {
    const onDismiss = vi.fn();
    render(<Toast message="Saved." onDismiss={onDismiss} />);
    expect(screen.getByRole("status")).toHaveTextContent("Saved.");
    act(() => vi.advanceTimersByTime(5_900));
    expect(onDismiss).not.toHaveBeenCalled();
    act(() => vi.advanceTimersByTime(100));
    expect(screen.getByRole("status")).toHaveClass("is-leaving");
    act(() => vi.advanceTimersByTime(200));
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });

  it("keeps an error on screen until the cross closes it", () => {
    const onDismiss = vi.fn();
    render(<Toast message="Could not add that picture." tone="error" onDismiss={onDismiss} />);
    act(() => vi.advanceTimersByTime(60_000));
    expect(onDismiss).not.toHaveBeenCalled();
    expect(screen.getByRole("alert")).toHaveTextContent("Could not add that picture.");
    expect(screen.getByRole("alert")).not.toHaveClass("is-leaving");
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    act(() => vi.advanceTimersByTime(200));
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });

  it("still fades the next info message after the cross closed one under the pointer", () => {
    const onDismiss = vi.fn();
    const { rerender } = render(<Toast message="First." onDismiss={onDismiss} />);
    fireEvent.mouseEnter(screen.getByRole("status"));
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    act(() => vi.advanceTimersByTime(200));
    expect(onDismiss).toHaveBeenCalledTimes(1);
    rerender(<Toast message={null} onDismiss={onDismiss} />);
    rerender(<Toast message="Second." onDismiss={onDismiss} />);
    act(() => vi.advanceTimersByTime(6_000));
    expect(screen.getByRole("status")).toHaveClass("is-leaving");
    act(() => vi.advanceTimersByTime(200));
    expect(onDismiss).toHaveBeenCalledTimes(2);
  });

  it("stays while pointed at, and the cross closes it at once", () => {
    const onDismiss = vi.fn();
    render(<Toast message="Saved." onDismiss={onDismiss} />);
    fireEvent.mouseEnter(screen.getByRole("status"));
    act(() => vi.advanceTimersByTime(30_000));
    expect(onDismiss).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    act(() => vi.advanceTimersByTime(200));
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });

  it("shows nothing without a message", () => {
    const { container } = render(<Toast message={null} onDismiss={vi.fn()} />);
    expect(container).toBeEmptyDOMElement();
  });
});
