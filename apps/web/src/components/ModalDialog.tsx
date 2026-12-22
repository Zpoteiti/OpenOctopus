/**
 * Accessible native `<dialog>` modal following Modern Web Guidance:
 * - No redundant `role="dialog"` / `aria-modal` attributes.
 * - Uses `closedby="any"` for light-dismiss + Esc, with the bounding-rect
 *   pointerdown/pointerup fallback when `closedBy` is unsupported.
 * - Guards `showModal()` so jsdom unit tests work cleanly.
 */

import { useEffect, useId, useRef, type ReactNode } from "react";

import { IconClose } from "./Icons";

export function ModalDialog({
  open,
  title,
  onClose,
  wide = false,
  closeLabel = "Close",
  children,
  testId,
}: {
  open: boolean;
  title: string;
  onClose: () => void;
  wide?: boolean;
  closeLabel?: string;
  children: ReactNode;
  testId?: string;
}) {
  const ref = useRef<HTMLDialogElement | null>(null);
  const titleId = useId();
  const pressedOutsideRef = useRef(false);

  useEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    if (open) {
      if (!dialog.open) {
        if (typeof dialog.showModal === "function") {
          dialog.showModal();
        } else {
          dialog.setAttribute("open", "");
        }
      }
    } else if (dialog.open) {
      if (typeof dialog.close === "function") {
        dialog.close();
      } else {
        dialog.removeAttribute("open");
      }
    }
  }, [open]);

  useEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    const handleClose = () => {
      dialog.returnValue = "";
      onClose();
    };
    dialog.addEventListener("close", handleClose);

    const hasNativeClosedBy =
      typeof HTMLDialogElement !== "undefined" && "closedBy" in HTMLDialogElement.prototype;
    const isOutside = (event: PointerEvent) => {
      const rect = dialog.getBoundingClientRect();
      return (
        event.clientX < rect.left ||
        event.clientX > rect.right ||
        event.clientY < rect.top ||
        event.clientY > rect.bottom
      );
    };
    const onPointerDown = (event: PointerEvent) => {
      pressedOutsideRef.current = isOutside(event);
    };
    const onPointerUp = (event: PointerEvent) => {
      if (pressedOutsideRef.current && isOutside(event) && dialog.open) {
        if (typeof dialog.close === "function") dialog.close();
        else {
          dialog.removeAttribute("open");
          onClose();
        }
      }
      pressedOutsideRef.current = false;
    };

    if (!hasNativeClosedBy) {
      dialog.addEventListener("pointerdown", onPointerDown);
      dialog.addEventListener("pointerup", onPointerUp);
    }
    return () => {
      dialog.removeEventListener("close", handleClose);
      if (!hasNativeClosedBy) {
        dialog.removeEventListener("pointerdown", onPointerDown);
        dialog.removeEventListener("pointerup", onPointerUp);
      }
    };
  }, [onClose]);

  if (!open) return null;

  return (
    <dialog
      ref={ref}
      data-testid={testId}
      aria-labelledby={titleId}
      className={wide ? "ovo-dialog ovo-dialog-wide" : "ovo-dialog"}
      {...({ closedby: "any" } as Record<string, string>)}
    >
      <div
        className="flex items-center justify-between gap-2 px-4 py-3"
        style={{ borderBottom: "1px solid var(--border)" }}
      >
        <h2
          id={titleId}
          className="truncate text-sm font-semibold"
          style={{ color: "var(--ink-primary)" }}
        >
          {title}
        </h2>
        <button
          type="button"
          data-testid={testId ? `${testId}-close` : undefined}
          aria-label={closeLabel}
          onClick={() => {
            const dialog = ref.current;
            if (dialog && typeof dialog.close === "function" && dialog.open) {
              dialog.close();
            } else {
              onClose();
            }
          }}
          className="ovo-btn-ghost rounded-md p-1"
          style={{ color: "var(--ink-muted)" }}
        >
          <IconClose size={15} />
        </button>
      </div>
      <div className="min-h-0 flex-1 overflow-auto p-4">{children}</div>
    </dialog>
  );
}
