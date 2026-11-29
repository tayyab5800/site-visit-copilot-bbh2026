import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import type {
  Evidence,
  HandoffRow,
  HandoffStatus,
  PhotoInfo,
  SmsDraft,
  SmsSentResult,
  VisitResult,
} from "../types";
import {
  extractExistingTechRows,
  extractOfferExtras,
  formatPhotoShortLabel,
  formatTime,
  photoUrl,
  STATUS_LABELS,
  type VisitIndex,
} from "../utils/visitHelpers";

const STATUS_LABEL: Record<HandoffStatus, string> = {
  ready: "Ready",
  warn: "Warning",
  blocked: "Blocked",
};

const MAX_SEND_CHARS = 320;

type EvidenceChipsProps = {
  evidence: Evidence[];
  apiBase: string;
  visitId: string;
  index: VisitIndex;
  prefix: string;
  onPreviewPhoto: (photo: PhotoInfo) => void;
};

export function EvidenceChips({
  evidence,
  apiBase,
  visitId,
  index,
  prefix,
  onPreviewPhoto,
}: EvidenceChipsProps) {
  if (evidence.length === 0) return null;

  return (
    <div className="evidence-row" aria-label="Supporting evidence">
      {evidence.map((ev, idx) => {
        if (ev.kind === "photo") {
          const info = index.photoByFile.get(ev.file);
          const label = formatPhotoShortLabel(
            ev.file,
            index.photoByFile,
            index.slotTitleById
          );
          return (
            <button
              key={`${prefix}-photo-${ev.file}-${idx}`}
              type="button"
              className="chip chip-photo"
              onClick={() =>
                onPreviewPhoto(
                  info ?? { file: ev.file, shows: label, quality: "ok", slots: [] }
                )
              }
            >
              <img
                src={photoUrl(apiBase, visitId, ev.file)}
                alt={label}
                className="chip-thumb"
                decoding="async"
              />
              <span className="chip-photo-label">{label}</span>
              {info && info.quality !== "ok" && (
                <>
                  {" "}
                  <span className={`quality-tag quality-${info.quality}`}>
                    {info.quality}
                  </span>
                </>
              )}
            </button>
          );
        }

        return (
          <span
            key={`${prefix}-tx-${ev.segment}-${idx}`}
            className="chip chip-transcript"
          >
            <span className="chip-meta">
              #{ev.segment} · {formatTime(ev.time)}
            </span>
            <span className="chip-quote">“{ev.quote}”</span>
          </span>
        );
      })}
    </div>
  );
}

type PlanningTabProps = {
  visit: VisitResult;
  apiBase: string;
  index: VisitIndex;
  row: HandoffRow | undefined;
  onJumpToItem: (itemId: string) => void;
  onPreviewPhoto: (photo: PhotoInfo) => void;
};

export function PlanningExistingTab({
  visit,
  apiBase,
  index,
  row,
  onJumpToItem,
  onPreviewPhoto,
}: PlanningTabProps) {
  const existingRows = extractExistingTechRows(index);
  const blockers = row?.items ?? [];

  return (
    <div className="team-tab-stack">
      <section className="card reonic-card">
        <div className="reonic-card-head">
          <div>
            <span className="reonic-step-chip">Existing technologies</span>
            <h2>What Copilot detected on site</h2>
            <p className="reonic-card-lead">
              Verified facts from photos and the customer conversation, ready to
              feed directly into solar &amp; heat pump planning.
            </p>
          </div>
          {row && (
            <span className={`handoff-pill handoff-pill-${row.status}`}>
              {row.status === "ready"
                ? "Planning ready"
                : `${STATUS_LABEL[row.status]} · ${row.count}`}
            </span>
          )}
        </div>

        {existingRows.length === 0 ? (
          <p className="empty-text">
            No existing technology items were found in this checklist template.
          </p>
        ) : (
          <ul className="existing-tech-list">
            {existingRows.map((item) => (
              <li key={item.key} className="existing-tech-row">
                <div className="existing-tech-main">
                  <div className="existing-tech-top">
                    <span className="existing-cat-tag">{item.category}</span>
                    <span className="existing-item-label">{item.label}</span>
                    <span className={`status-badge status-${item.status}`}>
                      {STATUS_LABELS[item.status]}
                    </span>
                  </div>
                  <p className="existing-item-answer">{item.answer}</p>
                  <EvidenceChips
                    evidence={item.evidence}
                    apiBase={apiBase}
                    visitId={visit.visitId}
                    index={index}
                    prefix={`existing-${item.itemId}`}
                    onPreviewPhoto={onPreviewPhoto}
                  />
                </div>
                <div className="existing-tech-action">
                  <button
                    type="button"
                    className="jump-link"
                    onClick={() => onJumpToItem(item.itemId)}
                  >
                    Edit in Site documentation
                  </button>
                </div>
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="card reonic-card">
        <div className="reonic-card-head">
          <div>
            <h3>Planning blockers &amp; warnings</h3>
            <p className="reonic-card-lead">
              {blockers.length === 0
                ? "All planning prerequisites are complete — planners can start immediately."
                : `${row?.summary ?? `${blockers.length} open item(s)`} before system sizing is finalized.`}
            </p>
          </div>
        </div>
        <TeamEntryList
          entries={blockers}
          index={index}
          emptyMessage="No open blockers — Planning can start right away."
          onJumpToItem={onJumpToItem}
        />
      </section>
    </div>
  );
}

type OfferTabProps = {
  visit: VisitResult;
  apiBase: string;
  index: VisitIndex;
  row: HandoffRow | undefined;
  onJumpToItem: (itemId: string) => void;
  onPreviewPhoto: (photo: PhotoInfo) => void;
};

export function OfferExtrasTab({
  visit,
  apiBase,
  index,
  row,
  onJumpToItem,
  onPreviewPhoto,
}: OfferTabProps) {
  const extras = extractOfferExtras(visit, row);

  return (
    <section className="card reonic-card">
      <div className="reonic-card-head">
        <div>
          <span className="reonic-step-chip">Extras · Additional components</span>
          <h2>Offer &amp; Extras suggested by Copilot</h2>
          <p className="reonic-card-lead">
            Site-driven additional components and scope exclusions detected from
            photos and transcript so costly surprises are captured before quoting.
          </p>
        </div>
        {row && (
          <span className={`handoff-pill handoff-pill-${row.status}`}>
            {extras.length === 0
              ? "No extras needed"
              : `${extras.length} suggested`}
          </span>
        )}
      </div>

      {extras.length === 0 ? (
        <div className="ready-banner">
          <p>
            No extra site-driven components flagged — standard offer components
            apply.
          </p>
        </div>
      ) : (
        <ul className="extras-list">
          {extras.map((extra, idx) => (
            <li key={`${extra.label}-${idx}`} className="extra-card">
              <div className="extra-card-head">
                <div className="extra-card-title-row">
                  <strong className="extra-card-title">{extra.label}</strong>
                  <span className="copilot-tag">Suggested by Copilot</span>
                </div>
                {extra.itemIds.length > 0 && (
                  <button
                    type="button"
                    className="jump-link"
                    onClick={() => onJumpToItem(extra.itemIds[0])}
                  >
                    Inspect in Site documentation
                  </button>
                )}
              </div>

              <p className="extra-card-reason">{extra.reason}</p>

              <EvidenceChips
                evidence={extra.evidence}
                apiBase={apiBase}
                visitId={visit.visitId}
                index={index}
                prefix={`extra-${idx}`}
                onPreviewPhoto={onPreviewPhoto}
              />

              {extra.source && (
                <div className="extra-card-links">
                  <a
                    href={extra.source}
                    target="_blank"
                    rel="noreferrer"
                    className="source-link"
                  >
                    Technical source
                  </a>
                </div>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

type SimpleTeamTabProps = {
  eyebrow: string;
  title: string;
  lead: string;
  emptyMessage: string;
  row: HandoffRow | undefined;
  index: VisitIndex;
  onJumpToItem: (itemId: string) => void;
};

export function SimpleTeamTab({
  eyebrow,
  title,
  lead,
  emptyMessage,
  row,
  index,
  onJumpToItem,
}: SimpleTeamTabProps) {
  const entries = row?.items ?? [];

  return (
    <section className="card reonic-card">
      <div className="reonic-card-head">
        <div>
          <span className="reonic-step-chip">{eyebrow}</span>
          <h2>{title}</h2>
          <p className="reonic-card-lead">{lead}</p>
        </div>
        {row && (
          <span className={`handoff-pill handoff-pill-${row.status}`}>
            {row.status === "ready"
              ? "Ready"
              : `${STATUS_LABEL[row.status]} · ${row.count}`}
          </span>
        )}
      </div>

      <TeamEntryList
        entries={entries}
        index={index}
        emptyMessage={emptyMessage}
        onJumpToItem={onJumpToItem}
      />
    </section>
  );
}

function TeamEntryList({
  entries,
  index,
  emptyMessage,
  onJumpToItem,
}: {
  entries: HandoffRow["items"];
  index: VisitIndex;
  emptyMessage: string;
  onJumpToItem: (itemId: string) => void;
}) {
  if (entries.length === 0) {
    return (
      <div className="ready-banner">
        <p>{emptyMessage}</p>
      </div>
    );
  }

  return (
    <ul className="handoff-item-list">
      {entries.map((entry, idx) => (
        <li
          key={`${entry.label}-${idx}`}
          className={`handoff-item-row handoff-item-${entry.status}`}
        >
          <span className={`handoff-pill handoff-pill-${entry.status}`}>
            {STATUS_LABEL[entry.status]}
          </span>
          <div className="handoff-item-copy">
            <span className="handoff-item-label">{entry.label}</span>
            <span className="handoff-item-reason">{entry.reason}</span>
          </div>
          {entry.itemIds.length > 0 && (
            <div className="handoff-item-jumps">
              {entry.itemIds.slice(0, 2).map((iid) => (
                <button
                  key={iid}
                  type="button"
                  className="jump-link"
                  onClick={() => onJumpToItem(iid)}
                >
                  {index.itemTitleById.get(iid) ?? "Edit in Site documentation"}
                </button>
              ))}
            </div>
          )}
        </li>
      ))}
    </ul>
  );
}

type HomeownerTabProps = {
  row: HandoffRow | undefined;
  index: VisitIndex;
  disabled: boolean;
  draft: SmsDraft | null;
  drafting: boolean;
  sending: boolean;
  sentResult: SmsSentResult | null;
  sendError: string | null;
  onDraftSms: () => Promise<void>;
  onApproveSend: (message: string) => Promise<void>;
  onJumpToItem: (itemId: string) => void;
};

export function HomeownerSmsTab({
  row,
  index,
  disabled,
  draft,
  drafting,
  sending,
  sentResult,
  sendError,
  onDraftSms,
  onApproveSend,
  onJumpToItem,
}: HomeownerTabProps) {
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const textareaId = useId();
  const helpId = useId();
  const errorId = useId();

  const [message, setMessage] = useState(draft?.message ?? "");
  const [edited, setEdited] = useState(false);
  const [fieldError, setFieldError] = useState<string | null>(null);

  useEffect(() => {
    if (draft) {
      setMessage(draft.message);
      setEdited(false);
      setFieldError(null);
    }
  }, [draft]);

  function validateMessage(text: string): string | null {
    const trimmed = text.trim();
    if (!trimmed) return "Enter an SMS message before sending.";
    if (trimmed.length > MAX_SEND_CHARS) {
      return `SMS message must be ${MAX_SEND_CHARS} characters or fewer.`;
    }
    return null;
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (sending || disabled) return;
    const err = validateMessage(message);
    if (err) {
      setFieldError(err);
      textareaRef.current?.focus();
      return;
    }
    setFieldError(null);
    await onApproveSend(message.trim());
  }

  const entries = row?.items ?? [];
  const charCount = message.length;
  const recommended = draft?.maxRecommendedChars ?? 120;
  const overRecommended = charCount > recommended;
  const describedBy = fieldError ? `${helpId} ${errorId}` : helpId;

  return (
    <div className="team-tab-stack">
      <section className="card reonic-card">
        <div className="reonic-card-head">
          <div>
            <span className="reonic-step-chip">Homeowner follow-up (SMS)</span>
            <h2>Ask the homeowner for missing items</h2>
            <p className="reonic-card-lead">
              Draft one concise message for any missing answers or photo retakes,
              review or edit it, then approve to send via Vonage SMS (or Reonic
              WhatsApp in production).
            </p>
          </div>
          {row && (
            <span className={`handoff-pill handoff-pill-${row.status}`}>
              {entries.length === 0
                ? "Nothing to request"
                : `${entries.length} item${entries.length === 1 ? "" : "s"} to request`}
            </span>
          )}
        </div>

        {!draft && !sentResult && (
          <div className="sms-inline-cta">
            <button
              type="button"
              className="btn-primary"
              disabled={disabled || drafting}
              onClick={() => {
                void onDraftSms();
              }}
            >
              {drafting ? "Drafting follow-up SMS…" : "Draft follow-up SMS"}
            </button>
          </div>
        )}

        {draft && !draft.configured && (
          <p className="notice notice-error" role="alert">
            SMS delivery is not configured on the server (set Vonage credentials
            in <code>.env</code>).
          </p>
        )}

        {sentResult && (
          <div className="sms-sent-box" role="status" aria-live="polite">
            <p className="sms-sent-title">SMS approved and sent via Vonage.</p>
            <p className="sms-sent-detail">
              Message ID: <code>{sentResult.messageId || "accepted"}</code> ·
              Sender: <strong>{sentResult.from}</strong> · {sentResult.charCount}{" "}
              chars
            </p>
            <p className="sms-sent-preview">“{sentResult.message}”</p>
            <div className="sms-actions">
              <button
                type="button"
                className="btn-secondary"
                disabled={disabled || drafting}
                onClick={() => {
                  void onDraftSms();
                }}
              >
                Draft another follow-up
              </button>
            </div>
          </div>
        )}

        {draft && !sentResult && (
          <form className="sms-form" onSubmit={handleSubmit} noValidate>
            <p className="sms-meta-row">
              <span>
                Sender: <strong>{draft.from}</strong>
              </span>
              <span>
                Recipient: <strong>configured test phone</strong>
              </span>
            </p>

            <div className="field">
              <label htmlFor={textareaId} className="field-label">
                Message to approve <span aria-hidden="true">*</span>
              </label>
              <textarea
                ref={textareaRef}
                id={textareaId}
                name="homeownerSms"
                className="freetext-input freetext-textarea sms-textarea"
                rows={3}
                maxLength={MAX_SEND_CHARS}
                required
                value={message}
                disabled={sending || disabled}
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
                  if (edited) setFieldError(validateMessage(message));
                }}
              />
              <div id={helpId} className="sms-help-row">
                <span>
                  {charCount} / {recommended} recommended chars (max{" "}
                  {MAX_SEND_CHARS})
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
                disabled={sending || drafting || disabled}
                onClick={() => {
                  void onDraftSms();
                }}
              >
                {drafting ? "Refreshing…" : "Refresh draft"}
              </button>
              <button
                type="submit"
                className="btn-primary"
                disabled={sending || disabled || !draft.configured}
              >
                {sending ? "Approving & sending…" : "Approve & send SMS"}
              </button>
            </div>
          </form>
        )}
      </section>

      <section className="card reonic-card">
        <div className="reonic-card-head">
          <div>
            <h3>Open items for the homeowner</h3>
            <p className="reonic-card-lead">
              Answering or uploading any item in Site documentation removes it
              from the homeowner request automatically.
            </p>
          </div>
        </div>
        <TeamEntryList
          entries={entries}
          index={index}
          emptyMessage="Nothing missing — no follow-up needed from the homeowner."
          onJumpToItem={onJumpToItem}
        />
      </section>
    </div>
  );
}
