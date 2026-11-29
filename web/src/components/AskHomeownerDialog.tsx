import {
  useEffect,
  useId,
  useRef,
  useState,
  type FormEvent,
} from "react";
import type { SmsDraft, SmsSentResult } from "../types";

type Props = {
  draft: SmsDraft | null;
  sending: boolean;
  sentResult: SmsSentResult | null;
  sendError: string | null;
  onApproveSend: (message: string) => Promise<void>;
  onClose: () => void;
};

const MAX_SEND_CHARS = 320;

export function AskHomeownerDialog({
  draft,
  sending,
  sentResult,
  sendError,
  onApproveSend,
  onClose,
}: Props) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);

  const titleId = useId();
  const textareaId = useId();
  const helpId = useId();
  const errorId = useId();

  const [message, setMessage] = useState("");
  const [edited, setEdited] = useState(false);
  const [fieldError, setFieldError] = useState<string | null>(null);

  useEffect(() => {
    if (draft) {
      setMessage(draft.message);
      setEdited(false);
      setFieldError(null);
    }
  }, [draft]);

  // Open/close native modal <dialog> cleanly (modern-web-guidance: dialog Rule 1)
  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;

    if (draft) {
      if (!dialog.open) {
        dialog.showModal();
      }
    } else if (dialog.open) {
      dialog.close();
    }
  }, [draft]);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;

    const handleClose = () => {
      // Reset returnValue so stale values do not leak across opens (modern-web-guidance: dialog)
      dialog.returnValue = "";
      onClose();
    };
    dialog.addEventListener("close", handleClose);
    return () => {
      dialog.removeEventListener("close", handleClose);
    };
  }, [onClose]);

  function validateMessage(text: string): string | null {
    const trimmed = text.trim();
    if (!trimmed) {
      return "Enter an SMS message before sending.";
    }
    if (trimmed.length > MAX_SEND_CHARS) {
      return `SMS message must be ${MAX_SEND_CHARS} characters or fewer.`;
    }
    return null;
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (sending) return;

    const validationError = validateMessage(message);
    if (validationError) {
      setFieldError(validationError);
      textareaRef.current?.focus();
      return;
    }

    setFieldError(null);
    await onApproveSend(message.trim());
  }

  const charCount = message.length;
  const recommended = draft?.maxRecommendedChars ?? 120;
  const overRecommended = charCount > recommended;
  const describedBy = fieldError ? `${helpId} ${errorId}` : helpId;

  return (
    <dialog
      ref={dialogRef}
      className="sms-dialog"
      aria-labelledby={titleId}
    >
      {draft && (
        <div className="dialog-inner sms-dialog-inner">
          <div className="dialog-head">
            <h1 id={titleId} className="dialog-title">
              Ask homeowner via SMS
            </h1>
            <button
              type="button"
              className="btn-secondary"
              disabled={sending}
              onClick={onClose}
            >
              Close
            </button>
          </div>

          <p className="sms-meta-row">
            <span>
              Sender: <strong>{draft.from}</strong>
            </span>
            <span>
              Recipient: <strong>configured test phone (VONAGE_TO_NUMBER)</strong>
            </span>
          </p>

          {draft.missingItems.length > 0 && (
            <div className="sms-missing-box">
              <span className="field-label">
                Missing items ({draft.missingItems.length}):
              </span>
              <ul className="sms-items-list">
                {draft.missingItems.map((item) => (
                  <li key={item} className="pill pill-muted">
                    {item}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {!draft.configured && (
            <p className="notice notice-error" role="alert">
              Vonage credentials or test phone are not configured in <code>.env</code>{" "}
              (set <code>VONAGE_API_KEY</code>, <code>VONAGE_API_SECRET</code>,{" "}
              <code>VONAGE_TO_NUMBER</code>).
            </p>
          )}

          {sentResult ? (
            <div className="sms-sent-box" role="status" aria-live="polite">
              <p className="sms-sent-title">
                SMS approved and sent via Vonage.
              </p>
              <p className="sms-sent-detail">
                Message ID: <code>{sentResult.messageId || "accepted"}</code> ·{" "}
                Sender: <strong>{sentResult.from}</strong> ·{" "}
                {sentResult.charCount} chars
              </p>
              <p className="sms-sent-preview">“{sentResult.message}”</p>
              <div className="sms-actions">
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
            <form
              method="POST"
              aria-labelledby={titleId}
              className="sms-form"
              onSubmit={handleSubmit}
              noValidate
            >
              <div className="field">
                <label htmlFor={textareaId} className="field-label">
                  Draft SMS message <span aria-hidden="true">*</span>
                </label>
                <textarea
                  ref={textareaRef}
                  id={textareaId}
                  name="message"
                  className="freetext-input freetext-textarea sms-textarea"
                  rows={3}
                  maxLength={MAX_SEND_CHARS}
                  required
                  autoFocus
                  value={message}
                  disabled={sending}
                  aria-describedby={describedBy}
                  aria-invalid={fieldError ? "true" : undefined}
                  onChange={(e) => {
                    const next = e.target.value;
                    setMessage(next);
                    setEdited(true);
                    if (fieldError && !validateMessage(next)) {
                      setFieldError(null);
                    }
                  }}
                  onBlur={() => {
                    if (edited) {
                      setFieldError(validateMessage(message));
                    }
                  }}
                />
                <div id={helpId} className="sms-help-row">
                  <span>
                    {charCount} / {recommended} recommended chars (max{" "}
                    {MAX_SEND_CHARS}; Vonage trial appends demo tag)
                  </span>
                  {overRecommended && (
                    <span className="unsaved-hint">
                      Over {recommended} chars — may split into 2 SMS segments
                    </span>
                  )}
                </div>
                {fieldError && (
                  <p id={errorId} className="notice notice-error" role="alert">
                    {fieldError}
                  </p>
                )}
              </div>

              {sendError && (
                <p className="notice notice-error" role="alert">
                  {sendError}
                </p>
              )}

              <div className="sms-actions">
                <button
                  type="button"
                  className="btn-secondary"
                  disabled={sending}
                  onClick={onClose}
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  className="btn-primary"
                  disabled={sending}
                >
                  {sending ? "Sending via Vonage…" : "Approve & Send SMS"}
                </button>
              </div>
            </form>
          )}
        </div>
      )}
    </dialog>
  );
}
