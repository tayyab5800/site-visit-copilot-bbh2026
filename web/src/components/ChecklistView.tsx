import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import type {
  ChecklistItem,
  Flag,
  ItemStatus,
  PhotoInfo,
  VisitResult,
} from "../types";
import {
  cleanShortTitle,
  formatPhotoShortLabel,
  isFillable,
  isItemRequired,
  photoUrl,
  STATUS_LABELS,
  type SegmentEntry,
  type VisitIndex,
} from "../utils/visitHelpers";
import { EvidenceChips } from "./TeamWorkspaceTabs";

export type SiteDocSelection =
  | { mode: "decisions" }
  | { mode: "photos" }
  | { mode: "segment"; segmentKey: string };

type Props = {
  visit: VisitResult;
  apiBase: string;
  index: VisitIndex;
  selection: SiteDocSelection;
  highlightedItemId: string | null;
  disabled?: boolean;
  savingItems: Record<string, boolean>;
  addingPhoto: boolean;
  onSelect: (next: SiteDocSelection) => void;
  onJumpToItem: (itemId: string) => void;
  onGoToPlanning: () => void;
  onPatchItem: (itemId: string, value: unknown) => Promise<void>;
  onAddPhotos: (files: File[]) => Promise<void>;
  onPreviewPhoto: (photo: PhotoInfo) => void;
};

/* Checklist descriptions can carry markdown and HTML marks; show them as plain text. */
function plainText(text: string): string {
  return text
    .replace(/<[^>]*>/g, "")
    .replace(/[*_`#]+/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

type SegmentFilter = "all" | "attention";

function FreetextEditor({
  itemId,
  title,
  value,
  rows,
  isSingleLine,
  disabled,
  saving,
  onSave,
}: {
  itemId: string;
  title: string;
  value: string;
  rows?: number;
  isSingleLine?: boolean;
  disabled: boolean;
  saving: boolean;
  onSave: (value: string) => Promise<void>;
}) {
  const [draft, setDraft] = useState(value);
  const inputId = useId();

  useEffect(() => {
    setDraft(value);
  }, [value]);

  const isDirty = draft.trim() !== value.trim();

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (disabled || saving) return;
    await onSave(draft);
  }

  return (
    <form className="freetext-form" onSubmit={handleSubmit}>
      <label htmlFor={inputId} className="visually-hidden">
        {title}
      </label>
      {isSingleLine ? (
        <input
          id={inputId}
          name={`freetext-${itemId}`}
          type="text"
          className="freetext-input"
          value={draft}
          placeholder="Enter answer…"
          disabled={disabled || saving}
          enterKeyHint="done"
          onChange={(e) => setDraft(e.target.value)}
        />
      ) : (
        <textarea
          id={inputId}
          name={`freetext-${itemId}`}
          className="freetext-input freetext-textarea"
          rows={rows ?? 2}
          value={draft}
          placeholder="Enter answer…"
          disabled={disabled || saving}
          onChange={(e) => setDraft(e.target.value)}
        />
      )}
      <div className="freetext-actions">
        <button
          type="submit"
          className="btn-secondary"
          disabled={disabled || saving}
        >
          {saving ? "Saving…" : "Save"}
        </button>
        {value.trim() !== "" && (
          <button
            type="button"
            className="btn-ghost"
            disabled={disabled || saving}
            onClick={() => {
              setDraft("");
              void onSave("");
            }}
          >
            Clear
          </button>
        )}
        {isDirty && !saving && (
          <span className="unsaved-hint">Unsaved edit</span>
        )}
      </div>
    </form>
  );
}

export function ChecklistView({
  visit,
  apiBase,
  index,
  selection,
  highlightedItemId,
  disabled = false,
  savingItems,
  addingPhoto,
  onSelect,
  onJumpToItem,
  onGoToPlanning,
  onPatchItem,
  onAddPhotos,
  onPreviewPhoto,
}: Props) {
  const [segmentFilter, setSegmentFilter] = useState<SegmentFilter>("all");
  const addPhotoInputId = useId();
  const detailPaneRef = useRef<HTMLDivElement | null>(null);

  const activeSegment: SegmentEntry | null =
    selection.mode === "segment"
      ? index.segmentByKey.get(selection.segmentKey) ?? index.segments[0] ?? null
      : null;

  const activeSegmentIndex = activeSegment
    ? index.segments.findIndex((s) => s.key === activeSegment.key)
    : -1;

  const prevSegment =
    activeSegmentIndex > 0 ? index.segments[activeSegmentIndex - 1] : null;
  const nextSegment =
    activeSegmentIndex >= 0 && activeSegmentIndex < index.segments.length - 1
      ? index.segments[activeSegmentIndex + 1]
      : null;

  // Scroll highlighted item into view when jumping from Needs your decision or Tabs 2-6
  useEffect(() => {
    if (!highlightedItemId || selection.mode !== "segment") return;
    const timer = window.setTimeout(() => {
      const el = document.getElementById(`item-${highlightedItemId}`);
      el?.scrollIntoView({ behavior: "smooth", block: "center" });
    }, 60);
    return () => window.clearTimeout(timer);
  }, [highlightedItemId, selection]);

  function openSegment(segKey: string) {
    setSegmentFilter("all");
    onSelect({ mode: "segment", segmentKey: segKey });
    detailPaneRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function openPhoto(file: string) {
    const info = index.photoByFile.get(file);
    const fallbackLabel = formatPhotoShortLabel(
      file,
      index.photoByFile,
      index.slotTitleById
    );
    onPreviewPhoto(
      info ?? { file, shows: fallbackLabel, quality: "ok", slots: [] }
    );
  }

  // Collect conflicts, risks, and missing items for the "Needs your decision" entry
  const conflictFlags = visit.flags.filter((f) => f.level === "conflict");
  const riskFlags = visit.flags.filter((f) => f.level === "risk");
  const missingItems = index.segments.flatMap((seg) =>
    seg.items
      .filter((it) => isFillable(it) && (it.result?.status ?? "missing") === "missing")
      .map((it) => ({ item: it, seg }))
  );
  const decisionCount =
    conflictFlags.length + riskFlags.length + missingItems.length;

  function renderFlagBanner(fl: Flag, idx: number, prefix: string) {
    return (
      <li key={`${prefix}-${fl.level}-${idx}`} className={`flag-row flag-${fl.level}`}>
        <span className={`flag-badge flag-badge-${fl.level}`}>{fl.level}</span>
        <div className="flag-content">
          <p className="flag-text">{fl.text}</p>
          {fl.evidence && fl.evidence.length > 0 && (
            <EvidenceChips
              evidence={fl.evidence}
              apiBase={apiBase}
              visitId={visit.visitId}
              index={index}
              prefix={`${prefix}-ev-${idx}`}
              onPreviewPhoto={onPreviewPhoto}
            />
          )}
          {(fl.itemIds.length > 0 || fl.source) && (
            <div className="flag-links">
              {fl.itemIds.map((iid) => {
                const segKey = index.itemSegmentKeyById.get(iid);
                const segCode = segKey ? index.segmentByKey.get(segKey)?.code : null;
                return (
                  <button
                    key={iid}
                    type="button"
                    className="jump-link"
                    onClick={() => onJumpToItem(iid)}
                  >
                    {segCode ? `${segCode} · ` : ""}
                    {index.itemTitleById.get(iid) ?? "Open item"}
                  </button>
                );
              })}
              {fl.source && (
                <a
                  href={fl.source}
                  target="_blank"
                  rel="noreferrer"
                  className="source-link"
                >
                  Source
                </a>
              )}
            </div>
          )}
        </div>
      </li>
    );
  }

  function renderItemBody(item: ChecklistItem) {
    if (item.type === "Title") {
      return <h3 className="item-title-heading">{item.title}</h3>;
    }

    if (item.type === "Description") {
      return (
        <div className="item-description-box">
          <strong>{item.title}</strong>
          {item.description && <p>{plainText(item.description)}</p>}
        </div>
      );
    }

    if (item.type === "Signature") {
      const signer =
        "signingPersonType" in item && item.signingPersonType
          ? item.signingPersonType
          : "Person";
      const required = Boolean("required" in item && item.required);
      return (
        <div className="item-signature">
          <span>
            {item.title}
            {required && (
              <span className="req-asterisk" aria-hidden="true">
                {" "}
                *
              </span>
            )}
          </span>
          <span
            className={
              required ? "status-badge status-needs_human" : "pill pill-muted"
            }
          >
            {required
              ? `Not signed yet (${signer})`
              : `Signature (${signer}) — signed on device`}
          </span>
        </div>
      );
    }

    if (!isFillable(item)) return null;

    const res = item.result;
    const status: ItemStatus = res?.status ?? "missing";
    const confidencePct = res ? Math.round(res.confidence * 100) : 0;
    const isSaving = Boolean(savingItems[item.id]);
    const req = isItemRequired(item);

    return (
      <>
        <div className="item-header">
          <div className="item-title-wrap">
            <span className="item-title">
              {item.title}
              {req && (
                <span className="req-asterisk" aria-hidden="true">
                  {" "}
                  *
                </span>
              )}
            </span>
            {req && <span className="visually-hidden">(required)</span>}
          </div>
          <div className="item-badges">
            {isSaving && <span className="pill pill-warn">Saving…</span>}
            <span className={`status-badge status-${status}`}>
              {STATUS_LABELS[status]}
            </span>
            {res && res.confidence > 0 && (
              <span className="pill pill-muted">{confidencePct}%</span>
            )}
          </div>
        </div>

        {"description" in item && item.description && (
          <p className="item-desc-inline">{plainText(item.description)}</p>
        )}

        {item.type === "Radio" && (
          <fieldset
            className="option-fieldset"
            disabled={disabled || isSaving}
          >
            <legend className="visually-hidden">{item.title}</legend>
            <div className="option-list">
              {item.parts.map((part) => {
                const selected = res?.value === part.id;
                const inputId = `radio-${item.id}-${part.id}`;
                return (
                  <label
                    key={part.id}
                    htmlFor={inputId}
                    className={
                      selected
                        ? "option-pill option-control option-selected"
                        : "option-pill option-control"
                    }
                  >
                    <input
                      id={inputId}
                      type="radio"
                      name={`radio-${item.id}`}
                      value={part.id}
                      checked={selected}
                      onChange={() => {
                        void onPatchItem(item.id, part.id);
                      }}
                    />
                    <span>{part.text}</span>
                  </label>
                );
              })}
              {typeof res?.value === "string" && res.value !== "" && (
                <button
                  type="button"
                  className="btn-ghost"
                  disabled={disabled || isSaving}
                  onClick={() => {
                    void onPatchItem(item.id, null);
                  }}
                >
                  Clear
                </button>
              )}
            </div>
          </fieldset>
        )}

        {item.type === "Checkbox" && (
          <fieldset
            className="option-fieldset"
            disabled={disabled || isSaving}
          >
            <legend className="visually-hidden">{item.title}</legend>
            <div className="option-list">
              {item.parts.map((part) => {
                const current = Array.isArray(res?.value) ? res.value : [];
                const checked = current.includes(part.id);
                const inputId = `cb-${item.id}-${part.id}`;
                return (
                  <label
                    key={part.id}
                    htmlFor={inputId}
                    className={
                      checked
                        ? "option-pill option-control option-selected"
                        : "option-pill option-control"
                    }
                  >
                    <input
                      id={inputId}
                      type="checkbox"
                      name={`cb-${item.id}`}
                      value={part.id}
                      checked={checked}
                      onChange={() => {
                        const next = checked
                          ? current.filter((id) => id !== part.id)
                          : [...current, part.id];
                        void onPatchItem(item.id, next);
                      }}
                    />
                    <span>{part.text}</span>
                  </label>
                );
              })}
            </div>
          </fieldset>
        )}

        {item.type === "Freetext" && (
          <FreetextEditor
            itemId={item.id}
            title={item.title}
            value={typeof res?.value === "string" ? res.value : ""}
            rows={item.rows}
            isSingleLine={item.isSingleLine}
            disabled={disabled}
            saving={isSaving}
            onSave={(nextVal) => onPatchItem(item.id, nextVal)}
          />
        )}

        {item.type === "Image" && (
          <div className="slot-grid">
            {item.parts.map((part) => {
              const slotMap =
                res?.value &&
                !Array.isArray(res.value) &&
                typeof res.value === "object"
                  ? (res.value as Record<string, string[]>)
                  : {};
              const files = slotMap[part.id] ?? [];
              const slotAlt = cleanShortTitle(part.title || item.title);
              return (
                <div key={part.id} className="photo-slot">
                  <div className="slot-head">
                    <span className="slot-title">{part.title}</span>
                    {part.required && <span className="req-tag">Required</span>}
                  </div>
                  {files.length === 0 ? (
                    <p className="empty-text">No photo assigned yet</p>
                  ) : (
                    <div className="slot-thumbs">
                      {files.map((file) => {
                        const info = index.photoByFile.get(file);
                        const label = formatPhotoShortLabel(
                          file,
                          index.photoByFile,
                          index.slotTitleById
                        );
                        return (
                          <button
                            key={file}
                            type="button"
                            className="thumb-btn"
                            onClick={() => openPhoto(file)}
                          >
                            <img
                              src={photoUrl(apiBase, visit.visitId, file)}
                              alt={slotAlt || label}
                              loading="lazy"
                            />
                            {info && info.quality !== "ok" && (
                              <span
                                className={`quality-tag quality-${info.quality}`}
                              >
                                {info.quality}
                              </span>
                            )}
                          </button>
                        );
                      })}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}

        {res?.note && <p className="item-note">{res.note}</p>}

        {res && res.evidence.length > 0 && (
          <EvidenceChips
            evidence={res.evidence}
            apiBase={apiBase}
            visitId={visit.visitId}
            index={index}
            prefix={`item-${item.id}`}
            onPreviewPhoto={onPreviewPhoto}
          />
        )}
      </>
    );
  }

  const visibleSegmentItems = activeSegment
    ? segmentFilter === "all"
      ? activeSegment.items
      : activeSegment.items.filter(
          (it) =>
            isFillable(it) && (it.result?.status ?? "missing") !== "filled"
        )
    : [];

  return (
    <div className="site-doc-workspace">
      {/* Left rail: "Needs your decision" + Reonic Block cards with numbered segment rows & completion rings */}
      <aside className="site-doc-rail" aria-label="Checklist blocks and segments">
        <div className="rail-card rail-priority-card">
          <button
            type="button"
            className={
              selection.mode === "decisions"
                ? "rail-row rail-decision-row is-active"
                : "rail-row rail-decision-row"
            }
            aria-current={selection.mode === "decisions" ? "true" : undefined}
            onClick={() => onSelect({ mode: "decisions" })}
          >
            <span className="rail-decision-dot" aria-hidden="true" />
            <span className="rail-row-label">Needs your decision</span>
            <span
              className={
                decisionCount > 0
                  ? "handoff-pill handoff-pill-warn"
                  : "handoff-pill handoff-pill-ready"
              }
            >
              {decisionCount}
            </span>
          </button>
        </div>

        {index.blocks.map((blk) => (
          <section
            key={`${blk.name}-${blk.bIdx}`}
            className="rail-card"
            aria-label={blk.name}
          >
            <h2 className="rail-block-title">{blk.name}</h2>
            <ul className="rail-seg-list">
              {blk.segments.map((seg) => {
                const isActive =
                  selection.mode === "segment" &&
                  activeSegment?.key === seg.key;
                return (
                  <li key={seg.key}>
                    <button
                      type="button"
                      className={isActive ? "rail-row is-active" : "rail-row"}
                      aria-current={isActive ? "true" : undefined}
                      onClick={() => openSegment(seg.key)}
                    >
                      <span
                        className="rail-seg-code"
                        style={{ background: seg.segColor }}
                      >
                        {seg.code}
                      </span>
                      <span className="rail-row-label">{seg.segName}</span>
                      <span
                        className={`completion-ring ring-${seg.ringState}`}
                        aria-label={
                          seg.ringState === "complete"
                            ? "Complete"
                            : seg.ringState === "attention"
                              ? "In progress"
                              : "Not started"
                        }
                      />
                    </button>
                  </li>
                );
              })}
            </ul>
          </section>
        ))}

        <div className="rail-card">
          <button
            type="button"
            className={
              selection.mode === "photos" ? "rail-row is-active" : "rail-row"
            }
            aria-current={selection.mode === "photos" ? "true" : undefined}
            onClick={() => onSelect({ mode: "photos" })}
          >
            <span className="rail-seg-code rail-photos-badge">Img</span>
            <span className="rail-row-label">
              Site photos ({visit.photos.length})
            </span>
          </button>
        </div>
      </aside>

      {/* Right detail pane: ONE segment at a time (or "Needs your decision" / "Site photos") */}
      <div ref={detailPaneRef} className="site-doc-detail">
        {selection.mode === "decisions" && (
          <section className="card reonic-segment-card">
            <div className="segment-pane-head">
              <div>
                <span className="reonic-step-chip">Triage first</span>
                <h2 className="segment-pane-title">Needs your decision</h2>
                <p className="reonic-card-lead">
                  Conflicts, site risks, and missing fields surfaced by Copilot —
                  click any item to jump straight to its segment.
                </p>
              </div>
              <div className="segment-pane-meta">
                {index.counts.missing > 0 ? (
                  <span className="missing-counter-pill">
                    {index.counts.missing} missing item
                    {index.counts.missing === 1 ? "" : "s"}
                  </span>
                ) : (
                  <span className="pill pill-ok">No missing items</span>
                )}
              </div>
            </div>

            {decisionCount === 0 ? (
              <div className="ready-banner">
                <p>
                  Everything is resolved — no open conflicts, risks, or missing
                  items.
                </p>
              </div>
            ) : (
              <div className="decision-groups">
                {conflictFlags.length > 0 && (
                  <div className="decision-group">
                    <h3 className="decision-group-title">
                      Conflicts to confirm ({conflictFlags.length})
                    </h3>
                    <ul className="flag-list">
                      {conflictFlags.map((fl, i) =>
                        renderFlagBanner(fl, i, "dec-conf")
                      )}
                    </ul>
                  </div>
                )}

                {riskFlags.length > 0 && (
                  <div className="decision-group">
                    <h3 className="decision-group-title">
                      Site risks to review ({riskFlags.length})
                    </h3>
                    <ul className="flag-list">
                      {riskFlags.map((fl, i) =>
                        renderFlagBanner(fl, i, "dec-risk")
                      )}
                    </ul>
                  </div>
                )}

                {missingItems.length > 0 && (
                  <div className="decision-group">
                    <h3 className="decision-group-title">
                      Missing items ({missingItems.length})
                    </h3>
                    <ul className="decision-missing-list">
                      {missingItems.map(({ item, seg }) => (
                        <li key={item.id} className="decision-missing-row">
                          <div className="decision-missing-info">
                            <span
                              className="rail-seg-code"
                              style={{ background: seg.segColor }}
                            >
                              {seg.code}
                            </span>
                            <span className="decision-missing-title">
                              {"title" in item && item.title
                                ? item.title
                                : item.id}
                            </span>
                            {isItemRequired(item) && (
                              <span className="req-tag">Required</span>
                            )}
                          </div>
                          <button
                            type="button"
                            className="jump-link"
                            onClick={() => onJumpToItem(item.id)}
                          >
                            Fill in {seg.code}
                          </button>
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
              </div>
            )}
          </section>
        )}

        {selection.mode === "photos" && (
          <section className="card reonic-segment-card">
            <div className="segment-pane-head">
              <div>
                <span className="reonic-step-chip">Site documentation</span>
                <h2 className="segment-pane-title">
                  Triaged Site Photos ({visit.photos.length})
                </h2>
              </div>
              {!disabled && (
                <label
                  htmlFor={addPhotoInputId}
                  className={
                    addingPhoto
                      ? "btn-secondary add-photo-btn is-busy"
                      : "btn-secondary add-photo-btn"
                  }
                >
                  <input
                    id={addPhotoInputId}
                    type="file"
                    accept="image/*"
                    multiple
                    className="visually-hidden"
                    disabled={addingPhoto}
                    onChange={(e) => {
                      const selected = Array.from(e.target.files ?? []);
                      e.target.value = "";
                      if (selected.length > 0) {
                        void onAddPhotos(selected);
                      }
                    }}
                  />
                  <span>{addingPhoto ? "Triaging photo…" : "+ Add photo"}</span>
                </label>
              )}
            </div>

            {visit.photos.length === 0 ? (
              <p className="empty-text">
                No photos attached yet. Use “+ Add photo” to triage one into the
                checklist.
              </p>
            ) : (
              <div className="photo-strip">
                {visit.photos.map((photo) => {
                  const shortLabel = formatPhotoShortLabel(
                    photo.file,
                    index.photoByFile,
                    index.slotTitleById
                  );
                  return (
                    <button
                      key={photo.file}
                      type="button"
                      className="photo-tile"
                      onClick={() => onPreviewPhoto(photo)}
                    >
                      <img
                        src={photoUrl(apiBase, visit.visitId, photo.file)}
                        alt={shortLabel}
                        loading="lazy"
                      />
                      <div className="photo-tile-body">
                        <div className="photo-tile-tags">
                          <span className={`quality-tag quality-${photo.quality}`}>
                            {photo.quality}
                          </span>
                          <span className="pill pill-muted">
                            {photo.slots.length} slot
                            {photo.slots.length === 1 ? "" : "s"}
                          </span>
                        </div>
                        <p className="photo-tile-label">{shortLabel}</p>
                        <p className="photo-shows">{photo.shows}</p>
                      </div>
                    </button>
                  );
                })}
              </div>
            )}
          </section>
        )}

        {selection.mode === "segment" && activeSegment && (
          <section className="card reonic-segment-card">
            <div className="segment-pane-head">
              <div className="segment-pane-title-wrap">
                <span className="segment-block-crumb">
                  {activeSegment.blockName}
                </span>
                <div className="segment-heading-row">
                  <span
                    className="segment-index"
                    style={{ background: activeSegment.segColor }}
                  >
                    {activeSegment.code}
                  </span>
                  <h2 className="segment-pane-title">{activeSegment.segName}</h2>
                </div>
              </div>

              <div className="segment-pane-meta">
                {activeSegment.missingRequiredCount > 0 ? (
                  <span className="missing-counter-pill">
                    {activeSegment.missingRequiredCount} required field
                    {activeSegment.missingRequiredCount === 1 ? "" : "s"} missing
                  </span>
                ) : activeSegment.missingCount > 0 ? (
                  <span className="missing-counter-pill">
                    {activeSegment.missingCount} missing item
                    {activeSegment.missingCount === 1 ? "" : "s"}
                  </span>
                ) : (
                  <span className="pill pill-ok">Segment complete</span>
                )}

                <div className="segment-stepper" aria-label="Segment navigation">
                  <button
                    type="button"
                    className="btn-icon"
                    aria-label="Previous segment"
                    disabled={!prevSegment}
                    onClick={() => prevSegment && openSegment(prevSegment.key)}
                  >
                    ↑
                  </button>
                  <button
                    type="button"
                    className="btn-icon"
                    aria-label="Next segment"
                    disabled={!nextSegment}
                    onClick={() => nextSegment && openSegment(nextSegment.key)}
                  >
                    ↓
                  </button>
                </div>

                <div
                  className="seg-filter-toggle"
                  role="group"
                  aria-label="Filter items in this segment"
                >
                  <button
                    type="button"
                    className={
                      segmentFilter === "all"
                        ? "seg-filter-btn active"
                        : "seg-filter-btn"
                    }
                    aria-pressed={segmentFilter === "all"}
                    onClick={() => setSegmentFilter("all")}
                  >
                    All ({activeSegment.totalFillable})
                  </button>
                  <button
                    type="button"
                    className={
                      segmentFilter === "attention"
                        ? "seg-filter-btn active"
                        : "seg-filter-btn"
                    }
                    aria-pressed={segmentFilter === "attention"}
                    onClick={() => setSegmentFilter("attention")}
                  >
                    Open ({activeSegment.totalFillable - activeSegment.filledCount})
                  </button>
                </div>
              </div>
            </div>

            {activeSegment.flags.length > 0 && (
              <div className="segment-flags-box" aria-label="Segment flags">
                <ul className="flag-list">
                  {activeSegment.flags.map((fl, i) =>
                    renderFlagBanner(fl, i, `seg-${activeSegment.key}`)
                  )}
                </ul>
              </div>
            )}

            {visibleSegmentItems.length === 0 ? (
              <div className="empty-state-card">
                <p className="empty-state-title">
                  All items in this segment are filled.
                </p>
                <button
                  type="button"
                  className="btn-secondary"
                  onClick={() => setSegmentFilter("all")}
                >
                  Show all items
                </button>
              </div>
            ) : (
              <div className="segment-items">
                {visibleSegmentItems.map((item) => (
                  <div
                    key={item.id}
                    id={`item-${item.id}`}
                    className={
                      highlightedItemId === item.id
                        ? "item-card item-highlighted"
                        : "item-card"
                    }
                  >
                    {renderItemBody(item)}
                  </div>
                ))}
              </div>
            )}

            <div className="segment-pane-footer">
              {nextSegment ? (
                <>
                  <button
                    type="button"
                    className="btn-next-segment"
                    onClick={() => openSegment(nextSegment.key)}
                  >
                    Go to next segment →
                  </button>
                  <p className="segment-footer-hint">
                    Next: {nextSegment.code} {nextSegment.segName}
                  </p>
                </>
              ) : (
                <>
                  <button
                    type="button"
                    className="btn-next-segment"
                    onClick={onGoToPlanning}
                  >
                    Continue to Planning &amp; Existing →
                  </button>
                  <p className="segment-footer-hint">
                    End of Site documentation — review downstream team readiness
                    next.
                  </p>
                </>
              )}
            </div>
          </section>
        )}
      </div>
    </div>
  );
}
