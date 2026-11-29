import { useEffect, useId, useRef, useState } from "react";
import type { VisitResult } from "../types";
import type { OfferExtraCard, VisitIndex } from "../utils/visitHelpers";

type Props = {
  open: boolean;
  visit: VisitResult;
  index: VisitIndex;
  offerExtras: OfferExtraCard[];
  onClose: () => void;
  onSynced?: () => void;
};

export function SyncDialog({
  open,
  visit,
  index,
  offerExtras,
  onClose,
  onSynced,
}: Props) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const pressedOutsideRef = useRef(false);
  const titleId = useId();
  const [confirmed, setConfirmed] = useState(false);

  function isOutsideDialog(clientX: number, clientY: number): boolean {
    const dlg = dialogRef.current;
    if (!dlg) return false;
    const rect = dlg.getBoundingClientRect();
    return (
      clientX < rect.left ||
      clientX > rect.right ||
      clientY < rect.top ||
      clientY > rect.bottom
    );
  }

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (open) {
      setConfirmed(false);
      if (!dialog.open) {
        dialog.showModal();
      }
    } else if (dialog.open) {
      dialog.close();
    }
  }, [open]);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    const handleClose = () => {
      dialog.returnValue = "";
      onClose();
    };
    dialog.addEventListener("close", handleClose);
    return () => dialog.removeEventListener("close", handleClose);
  }, [onClose]);

  const openRiskAndConflictFlags = visit.flags.filter(
    (f) => f.level === "risk" || f.level === "conflict"
  );
  const readyTeams = (visit.handoff ?? []).filter(
    (r) => r.status === "ready"
  ).length;
  const totalTeams = (visit.handoff ?? []).length || 5;

  return (
    <dialog
      ref={dialogRef}
      className="sync-dialog"
      aria-labelledby={titleId}
      onPointerDown={(event) => {
        pressedOutsideRef.current = isOutsideDialog(event.clientX, event.clientY);
      }}
      onPointerUp={(event) => {
        if (
          pressedOutsideRef.current &&
          isOutsideDialog(event.clientX, event.clientY)
        ) {
          onClose();
        }
        pressedOutsideRef.current = false;
      }}
    >
      <div className="dialog-inner sync-dialog-inner">
        <div className="dialog-head">
          <div>
            <span className="pill pill-warn">Demo preview: nothing is sent</span>
            <h1 id={titleId} className="dialog-title sync-title">
              Sync to Reonic
            </h1>
          </div>
          <button type="button" className="btn-secondary" onClick={onClose}>
            Close
          </button>
        </div>

        {confirmed ? (
          <div className="sync-success-box" role="status" aria-live="polite">
            <p className="sync-success-title">
              Sync preview confirmed — no external request was sent.
            </p>
            <p className="sync-success-copy">
              In production, Site Visit Copilot writes{" "}
              <strong>
                {index.counts.filled} verified answers
              </strong>
              , <strong>{visit.photos.length} sorted site photos</strong>, and{" "}
              <strong>
                {offerExtras.length} suggested offer extra
                {offerExtras.length === 1 ? "" : "s"}
              </strong>{" "}
              back to Reonic via webhook and REST API.
            </p>
            <div className="sync-actions">
              <button
                type="button"
                className="btn-primary"
                autoFocus
                onClick={onClose}
              >
                Done
              </button>
            </div>
          </div>
        ) : (
          <>
            <p className="sync-intro">
              Review what Copilot would write back to Reonic for visit{" "}
              <strong>{visit.visitId}</strong>. This is a local demo preview —
              nothing leaves your machine.
            </p>

            <dl className="sync-summary-grid">
              <div className="sync-metric">
                <dt>Verified checklist answers</dt>
                <dd>
                  {index.counts.filled} / {index.totalFillable}
                </dd>
              </div>
              <div className="sync-metric">
                <dt>Open risk &amp; conflict flags</dt>
                <dd>{openRiskAndConflictFlags.length}</dd>
              </div>
              <div className="sync-metric">
                <dt>Suggested Offer Extras</dt>
                <dd>{offerExtras.length}</dd>
              </div>
              <div className="sync-metric">
                <dt>Teams ready to start</dt>
                <dd>
                  {readyTeams} / {totalTeams}
                </dd>
              </div>
            </dl>

            <div className="sync-targets">
              <h2 className="sync-subhead">Reonic destinations</h2>
              <ul className="sync-target-list">
                <li>
                  <strong>Site documentation checklist:</strong>{" "}
                  {index.counts.filled} filled answers + {visit.photos.length}{" "}
                  slot-mapped photos ({index.counts.missing} missing,{" "}
                  {index.counts.conflict} conflict)
                </li>
                <li>
                  <strong>Offer → Extras (Additional components):</strong>{" "}
                  {offerExtras.length > 0
                    ? offerExtras.map((e) => e.label).join(", ")
                    : "No extra components flagged"}
                </li>
                <li>
                  <strong>Open flags carried forward:</strong>{" "}
                  {openRiskAndConflictFlags.length} risk/conflict flag
                  {openRiskAndConflictFlags.length === 1 ? "" : "s"}
                </li>
              </ul>
            </div>

            <div className="sync-actions">
              <button
                type="button"
                className="btn-secondary"
                autoFocus
                onClick={onClose}
              >
                Cancel
              </button>
              <button
                type="button"
                className="btn-primary"
                onClick={() => {
                  setConfirmed(true);
                  onSynced?.();
                }}
              >
                Confirm demo sync
              </button>
            </div>
          </>
        )}
      </div>
    </dialog>
  );
}
