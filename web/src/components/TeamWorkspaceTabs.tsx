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
import type { WorkspaceTabId } from "./WorkflowTabs";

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

const FILLABLE = new Set(["Radio", "Checkbox", "Freetext", "Image"]);

function visitCounts(visit: VisitResult) {
  let total = 0;
  let filled = 0;
  let conflicts = 0;
  let missing = 0;
  let needsPerson = 0;
  for (const block of visit.checklist.blocks ?? []) {
    for (const seg of block.segments ?? []) {
      for (const item of seg.items ?? []) {
        if (!FILLABLE.has(item.type)) continue;
        const status = (item as { result?: { status?: string } }).result?.status;
        total += 1;
        if (status === "filled") filled += 1;
        if (status === "conflict") conflicts += 1;
        if (status === "missing") missing += 1;
        if (status === "needs_human") needsPerson += 1;
      }
    }
  }
  return { total, filled, missing, conflicts, needsPerson };
}

type PlanSideNavProps = {
  visit: VisitResult;
  index: VisitIndex;
  active: WorkspaceTabId;
  onNavigate: (tab: WorkspaceTabId) => void;
};

function rowSummary(row: HandoffRow | undefined, readyText: string): string {
  if (!row || row.status === "ready") return readyText;
  return `${STATUS_LABEL[row.status]} · ${row.count}`;
}

/* Left step list shared by tabs 2-6 (like Reonic's planning steps), with the visit's key figures. */
export function PlanSideNav({ visit, index, active, onNavigate }: PlanSideNavProps) {
  const counts = visitCounts(visit);
  const existingRows = extractExistingTechRows(index);
  const hasExisting = existingRows.some(
    (r) => r.status === "filled" && !/^no\b/i.test(r.answer.trim())
  );
  const extrasCount = extractOfferExtras(visit, index.handoffByTeam.get("offer")).length;
  const homeowner = index.handoffByTeam.get("homeowner");
  const steps: { key: WorkspaceTabId; roman: string; title: string; sub: string }[] = [
    { key: "site-doc", roman: "I", title: "Site documentation", sub: `${counts.filled} of ${counts.total} verified` },
    {
      key: "planning",
      roman: "II",
      title: "Existing",
      sub: hasExisting ? "Customer already has something" : "No existing technologies",
    },
    { key: "offer", roman: "III", title: "Extras", sub: extrasCount === 0 ? "Nothing extra" : `${extrasCount} suggested` },
    { key: "grid", roman: "IV", title: "Grid registration", sub: rowSummary(index.handoffByTeam.get("grid"), "Ready") },
    { key: "crew", roman: "V", title: "Install crew", sub: rowSummary(index.handoffByTeam.get("crew"), "Clear access") },
    {
      key: "homeowner",
      roman: "VI",
      title: "Homeowner (SMS)",
      sub: !homeowner || homeowner.count === 0 ? "Nothing to ask" : `${homeowner.count} to ask`,
    },
  ];
  return (
    <aside className="rx-plan-nav" aria-label="Workflow steps">
      <ol className="rx-plan-steps">
        {steps.map((step) => (
          <li key={step.key}>
            <button
              type="button"
              className={step.key === active ? "rx-plan-step is-active" : "rx-plan-step"}
              aria-current={step.key === active ? "step" : undefined}
              onClick={() => onNavigate(step.key)}
            >
              <span className="rx-roman">{step.roman}</span>
              <span className="rx-plan-step-text">
                <strong>{step.title}</strong>
                <small>{step.sub}</small>
              </span>
            </button>
          </li>
        ))}
      </ol>
      <dl className="rx-plan-kpis">
        <div>
          <dt>Verified items</dt>
          <dd>
            {counts.filled} / {counts.total}
          </dd>
        </div>
        <div>
          <dt>Missing</dt>
          <dd>{counts.missing}</dd>
        </div>
        <div>
          <dt>Conflicts</dt>
          <dd>{counts.conflicts}</dd>
        </div>
        <div>
          <dt>Needs a person</dt>
          <dd>{counts.needsPerson}</dd>
        </div>
        <div>
          <dt>Photos</dt>
          <dd>{visit.photos.length}</dd>
        </div>
        <div>
          <dt>Flags</dt>
          <dd>{visit.flags.length}</dd>
        </div>
      </dl>
    </aside>
  );
}

function PlanFooter({ onPrevious, onNext }: { onPrevious: () => void; onNext: () => void }) {
  return (
    <div className="rx-plan-foot">
      <button type="button" className="rx-btn-ghost" onClick={onPrevious}>
        ← Previous
      </button>
      <button type="button" className="rx-btn-primary" onClick={onNext}>
        Save &amp; Next →
      </button>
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
  onPrevious: () => void;
  onNext: () => void;
  onNavigate: (tab: WorkspaceTabId) => void;
};

export function PlanningExistingTab({
  visit,
  apiBase,
  index,
  row,
  onJumpToItem,
  onPreviewPhoto,
  onPrevious,
  onNext,
  onNavigate,
}: PlanningTabProps) {
  const existingRows = extractExistingTechRows(index);
  const blockers = row?.items ?? [];
  const hasExisting = existingRows.some(
    (r) => r.status === "filled" && !/^no\b/i.test(r.answer.trim())
  );

  return (
    <div className="rx-planning">
      <PlanSideNav visit={visit} index={index} active="planning" onNavigate={onNavigate} />
      <section className="rx-plan-card" aria-labelledby="rx-existing-title">
        <div className="rx-plan-card-head">
          <span className="rx-plan-card-icon" aria-hidden="true">
            II
          </span>
          <h2 id="rx-existing-title">Existing technologies</h2>
          <span className="rx-tag">Filled by Copilot</span>
          {row && (
            <span className={`rx-row-status rx-row-status-${row.status}`}>
              {row.status === "ready" ? "Planning ready" : `${STATUS_LABEL[row.status]} · ${row.count}`}
            </span>
          )}
        </div>

        <p className="rx-info">
          <span className="rx-info-icon" aria-hidden="true">
            i
          </span>
          What the customer already has, as Copilot found it in the photos and the conversation. It
          feeds the savings comparison; change any answer in Site documentation.
        </p>

        <div className="rx-choice-row" role="radiogroup" aria-label="Existing technologies">
          <div className={hasExisting ? "rx-choice" : "rx-choice is-selected"} role="radio" aria-checked={!hasExisting}>
            <span className="rx-choice-mark" aria-hidden="true" />
            <span className="rx-choice-text">
              <strong>No existing technologies</strong>
              <small>No solar, battery, EV charger, EV or heat pump yet.</small>
            </span>
          </div>
          <div className={hasExisting ? "rx-choice is-selected" : "rx-choice"} role="radio" aria-checked={hasExisting}>
            <span className="rx-choice-mark" aria-hidden="true" />
            <span className="rx-choice-text">
              <strong>Customer already has something</strong>
              <small>Existing systems or the current heating, as found by Copilot.</small>
            </span>
          </div>
        </div>

        <p className="rx-subtle-label">What Copilot found</p>
        {existingRows.length === 0 ? (
          <p className="rx-empty">No existing-technology items in this checklist.</p>
        ) : (
          <ul className="rx-check-list">
            {existingRows.map((item) => (
              <li key={item.key} className="rx-check-row">
                <span className={`rx-state-icon rx-state-icon-${item.status}`} aria-hidden="true" />
                <div className="rx-check-body">
                  <div className="rx-check-top">
                    <span className="rx-check-label">{item.label}</span>
                    <span className={`rx-state rx-state-${item.status}`}>{STATUS_LABELS[item.status]}</span>
                  </div>
                  <p className="rx-check-answer">{item.answer}</p>
                  <EvidenceChips
                    evidence={item.evidence}
                    apiBase={apiBase}
                    visitId={visit.visitId}
                    index={index}
                    prefix={`existing-${item.itemId}`}
                    onPreviewPhoto={onPreviewPhoto}
                  />
                </div>
                <button type="button" className="rx-link" onClick={() => onJumpToItem(item.itemId)}>
                  Edit
                </button>
              </li>
            ))}
          </ul>
        )}

        {blockers.length > 0 && (
          <>
            <p className="rx-subtle-label">Open before planning can start</p>
            <TeamEntryList
              entries={blockers}
              index={index}
              emptyMessage="No open blockers. Planning can start right away."
              onJumpToItem={onJumpToItem}
            />
          </>
        )}

        <PlanFooter onPrevious={onPrevious} onNext={onNext} />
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
  onPrevious: () => void;
  onNext: () => void;
  onNavigate: (tab: WorkspaceTabId) => void;
};

export function OfferExtrasTab({
  visit,
  apiBase,
  index,
  row,
  onJumpToItem,
  onPreviewPhoto,
  onPrevious,
  onNext,
  onNavigate,
}: OfferTabProps) {
  const extras = extractOfferExtras(visit, row);

  return (
    <div className="rx-planning">
      <PlanSideNav visit={visit} index={index} active="offer" onNavigate={onNavigate} />
      <section className="rx-plan-card" aria-labelledby="rx-extras-title">
        <div className="rx-plan-card-head">
          <h2 className="rx-variant">
            Variant <span>Copilot suggestions</span>
          </h2>
          {row && (
            <span className={`rx-row-status rx-row-status-${row.status}`}>
              {extras.length === 0 ? "No extras needed" : `${extras.length} suggested`}
            </span>
          )}
        </div>

        <div className="rx-plan-section-title">
          <span className="rx-num-box">III</span>
          <h3 id="rx-extras-title">Extras</h3>
        </div>

        <div className="rx-plan-group">
          <h4>Subsidies</h4>
          <p className="rx-muted">Subsidies stay with the planner in Reonic; Copilot adds nothing here.</p>
        </div>

        <div className="rx-plan-group">
          <h4>Additional components</h4>
          <p className="rx-muted">
            Components that belong in the total price because of what Copilot found on site.
          </p>
          {extras.length === 0 ? (
            <p className="rx-empty">No site-driven extras: the standard components apply.</p>
          ) : (
            <ul className="rx-extra-list">
              {extras.map((extra, idx) => (
                <li key={`${extra.label}-${idx}`} className="rx-extra-row">
                  <div className="rx-extra-main">
                    <div className="rx-extra-top">
                      <strong>{extra.label}</strong>
                      <span className="copilot-tag">Suggested by Copilot</span>
                    </div>
                    <p className="rx-muted">{extra.reason}</p>
                    <EvidenceChips
                      evidence={extra.evidence}
                      apiBase={apiBase}
                      visitId={visit.visitId}
                      index={index}
                      prefix={`extra-${idx}`}
                      onPreviewPhoto={onPreviewPhoto}
                    />
                    {extra.source && (
                      <a href={extra.source} target="_blank" rel="noreferrer" className="source-link">
                        Technical source
                      </a>
                    )}
                  </div>
                  <div className="rx-extra-side">
                    <span className="rx-price">Price set in Reonic</span>
                    {extra.itemIds.length > 0 && (
                      <button type="button" className="rx-link" onClick={() => onJumpToItem(extra.itemIds[0])}>
                        Inspect
                      </button>
                    )}
                  </div>
                </li>
              ))}
            </ul>
          )}
        </div>

        <div className="rx-plan-group">
          <h4>Optional components</h4>
          <p className="rx-muted">Optional upgrades the customer can choose from. None suggested for this visit.</p>
        </div>

        <PlanFooter onPrevious={onPrevious} onNext={onNext} />
      </section>
    </div>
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
