import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useKeys } from "./useKeys";

function Harness({ onEnter, onJ }: { onEnter: () => void; onJ: () => void }) {
  useKeys({ Enter: onEnter, j: onJ });
  return (
    <div>
      <button type="button">Sort by seed</button>
      <a href="/runs/run_000001">run_000001</a>
      <input aria-label="Filter runs" />
      <p>plain text</p>
    </div>
  );
}

const setup = () => {
  const onEnter = vi.fn();
  const onJ = vi.fn();
  render(<Harness onEnter={onEnter} onJ={onJ} />);
  return { onEnter, onJ };
};

describe("useKeys", () => {
  // Enter on a focused button or link must activate that control. The Runs page
  // binds Enter to "open the highlighted row", and the hook used to cancel the
  // key everywhere, so keyboard users could not sort, clear a filter or follow
  // a link with Enter.
  it.each([
    ["button", () => screen.getByRole("button")],
    ["link", () => screen.getByRole("link")],
  ])("leaves Enter on a focused %s to the browser", (_name, target) => {
    const { onEnter } = setup();
    const element = target();
    element.focus();
    const notCancelled = fireEvent.keyDown(element, { key: "Enter" });
    expect(notCancelled).toBe(true);
    expect(onEnter).not.toHaveBeenCalled();
  });

  it("still handles Enter when focus is on the page itself", () => {
    const { onEnter } = setup();
    const notCancelled = fireEvent.keyDown(document.body, { key: "Enter" });
    expect(notCancelled).toBe(false);
    expect(onEnter).toHaveBeenCalledOnce();
  });

  it("still handles letter shortcuts on a focused button, but not while typing", () => {
    const { onJ } = setup();
    fireEvent.keyDown(screen.getByRole("button"), { key: "j" });
    expect(onJ).toHaveBeenCalledOnce();
    fireEvent.keyDown(screen.getByRole("textbox"), { key: "j" });
    expect(onJ).toHaveBeenCalledOnce();
  });

  it("ignores keys pressed with a modifier", () => {
    const { onJ } = setup();
    fireEvent.keyDown(document.body, { key: "j", metaKey: true });
    expect(onJ).not.toHaveBeenCalled();
  });
});
