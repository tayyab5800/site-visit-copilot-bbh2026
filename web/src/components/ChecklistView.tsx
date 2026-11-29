import {
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type FormEvent,
} from "react";
import type {
  ChecklistItem,
  Evidence,
  ItemStatus,
  PhotoInfo,
  SmsSentResult,
  VisitResult,
} from "../types";
import { HandoffPanel } from "./HandoffPanel";

type Props = {
  visit: VisitResult;
  apiBase: string;
  disabled?: boolean;
  savingItems: Record<string, boolean>;
  addingPhoto: boolean;
  draftingSms: boolean;
  lastSms: SmsSentResult | null;
  onPatchItem: (itemId: string, value: unknown) => Promise<void>;
  onAddPhotos: (files: File[]) => Promise<void>;
  onAskHomeowner: () => Promise<void>;
};

type StatusFilter = "all" | ItemStatus;

const STATUS_LABELS: Record<ItemStatus, string> = {
  filled: "Filled",
  conflict: "Conflict",
  needs_human: "Needs review",
  missing: "Missing",
};

function formatTime(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds));
  const mins = Math.floor(total / 60);
  const secs = total % 60;
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

function photoUrl(apiBase: string, visitId: string, file: string): string {
  return `${apiBase}/visits/${encodeURIComponent(visitId)}/photos/${encodeURIComponent(file)}`;
}

function cleanShortTitle(raw: string): string {
  const noParens = raw.replace(/\s*\([^)]*\)/g, "");
  return noParens.replace(/\s+/g, " ").trim().replace(/[?:.]+$/, "");
}

function shortenPhrase(cleaned: string): string {
  if (cleaned.length <= 28) return cleaned;
  const beforeClause = cleaned.split(/\s*(?:,|;|\bon\b|\bshowing\b|\bwith\b)\s*/i)[0]?.trim();
  if (beforeClause && beforeClause.length >= 6 && beforeClause.length <= 28) {
    return beforeClause;
  }
  const words = cleaned.split(/\s+/);
  let out = "";
  for (const w of words) {
    const candidate = out ? `${out} ${w}` : w;
    if (candidate.length > 28 && out) break;
    out = candidate;
  }
  return out || cleaned.slice(0, 28).trimEnd();
}

function formatPhotoShortLabel(
  file: string,
  photoByFile: Map<string, PhotoInfo>,
  slotTitleById: Map<string, string>
): string {
  const info = photoByFile.get(file);
  if (info && info.slots.length > 0) {
    for (const sid of info.slots) {
      const slotTitle = slotTitleById.get(sid);
      if (slotTitle) {
        const cleaned = cleanShortTitle(slotTitle);
        if (cleaned) {
          const concise = shortenPhrase(cleaned);
          return /photo|foto/i.test(concise) ? concise : `${concise} photo`;
        }
      }
    }
  }
  if (info?.shows) {
    const firstClause = cleanShortTitle(info.shows.split(/[.;,:]/)[0] ?? "");
    if (firstClause) {
      const words = firstClause.split(/\s+/).slice(0, 4).join(" ");
      return /photo|foto/i.test(words) ? words : `${words} photo`;
    }
  }
  return "Site photo";
}

function isFillable(
  item: ChecklistItem
): item is Extract<
  ChecklistItem,
  { type: "Radio" | "Checkbox" | "Freetext" | "Image" }
> {
  return (
    item.type === "Radio" ||
    item.type === "Checkbox" ||
    item.type === "Freetext" ||
    item.type === "Image"
  );
}

type FreetextEditorProps = {
  itemId: string;
  title: string;
  value: string;
  rows?: number;
  isSingleLine?: boolean;
  disabled: boolean;
  saving: boolean;
  onSave: (value: string) => Promise<void>;
};

function FreetextEditor({
  itemId,
  title,
  value,
  rows,
  isSingleLine,
  disabled,
  saving,
  onSave,
}: FreetextEditorProps) {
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
        {isDirty && !saving && <span className="unsaved-hint">Unsaved</span>}
      </div>
    </form>
  );
}

export function ChecklistView({
  visit,
  apiBase,
  disabled = false,
  savingItems,
  addingPhoto,
  draftingSms,
  lastSms,
  onPatchItem,
  onAddPhotos,
  onAskHomeowner,
}: Props) {
  const [filter, setFilter] = useState<StatusFilter>("all");
  const [highlightedItemId, setHighlightedItemId] = useState<string | null>(
    null
  );
  const [previewPhoto, setPreviewPhoto] = useState<PhotoInfo | null>(null);

  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const dialogTitleId = useId();
  const addPhotoInputId = useId();

  const photoByFile = useMemo(() => {
    const map = new Map<string, PhotoInfo>();
    for (const p of visit.photos) {
      map.set(p.file, p);
    }
    return map;
  }, [visit.photos]);

  const slotTitleById = useMemo(() => {
    const map = new Map<string, string>();
    for (const block of visit.checklist.blocks) {
      for (const seg of block.segments) {
        for (const item of seg.items) {
          if (item.type === "Image" && "parts" in item && Array.isArray(item.parts)) {
            for (const part of item.parts) {
              if (part.id && part.title) {
                map.set(part.id, part.title);
              }
            }
          }
        }
      }
    }
    return map;
  }, [visit.checklist]);

  const itemTitleById = useMemo(() => {
    const map = new Map<string, string>();
    for (const block of visit.checklist.blocks) {
      for (const seg of block.segments) {
        for (const item of seg.items) {
          if ("title" in item && item.title) {
            map.set(item.id, item.title);
          }
        }
      }
    }
    return map;
  }, [visit.checklist]);

  const counts = useMemo(() => {
    const tally: Record<ItemStatus, number> = {
      filled: 0,
      conflict: 0,
      needs_human: 0,
      missing: 0,
    };
    for (const block of visit.checklist.blocks) {
      for (const seg of block.segments) {
        for (const item of seg.items) {
          if (isFillable(item) && item.result) {
            tally[item.result.status] += 1;
          }
        }
      }
    }
    return tally;
  }, [visit.checklist]);

  const totalFillable =
    counts.filled + counts.conflict + counts.needs_human + counts.missing;

  // Open/close native modal <dialog> cleanly and attach Safari light-dismiss fallback
  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;

    if (previewPhoto) {
      if (!dialog.open) {
        dialog.showModal();
      }
    } else if (dialog.open) {
      dialog.close();
    }
  }, [previewPhoto]);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;

    const handleClose = () => {
      dialog.returnValue = "";
      setPreviewPhoto(null);
    };
    dialog.addEventListener("close", handleClose);

    // Fallback for browsers without native <dialog closedby="any"> (e.g. Safari)
    if (!("closedBy" in HTMLDialogElement.prototype)) {
      const outside = (e: PointerEvent) => {
        const r = dialog.getBoundingClientRect();
        return (
          e.clientX < r.left ||
          e.clientX > r.right ||
          e.clientY < r.top ||
          e.clientY > r.bottom
        );
      };
      let pressedOutside = false;
      const onDown = (e: PointerEvent) => {
        pressedOutside = outside(e);
      };
      const onUp = (e: PointerEvent) => {
        if (pressedOutside && outside(e)) {
          dialog.close();
        }
      };
      dialog.addEventListener("pointerdown", onDown);
      dialog.addEventListener("pointerup", onUp);
      return () => {
        dialog.removeEventListener("close", handleClose);
        dialog.removeEventListener("pointerdown", onDown);
        dialog.removeEventListener("pointerup", onUp);
      };
    }

    return () => {
      dialog.removeEventListener("close", handleClose);
    };
  }, []);

  function openPhotoPreview(file: string) {
    const known = photoByFile.get(file);
    setPreviewPhoto(known ?? { file, shows: file, quality: "ok", slots: [] });
  }

  function jumpToItem(itemId: string) {
    setFilter("all");
    setHighlightedItemId(itemId);
    requestAnimationFrame(() => {
      const el = document.getElementById(`item-${itemId}`);
      if (el) {
        let parent = el.parentElement;
        while (parent) {
          if (parent.tagName === "DETAILS") {
            (parent as HTMLDetailsElement).open = true;
          }
          parent = parent.parentElement;
        }
        el.scrollIntoView({ behavior: "smooth", block: "center" });
      }
    });
  }

  function jumpToSegment(segmentDomId: string) {
    setFilter("all");
    requestAnimationFrame(() => {
      const el = document.getElementById(segmentDomId);
      if (el) {
        if (el.tagName === "DETAILS") {
          (el as HTMLDetailsElement).open = true;
        }
        let parent = el.parentElement;
        while (parent) {
          if (parent.tagName === "DETAILS") {
            (parent as HTMLDetailsElement).open = true;
          }
          parent = parent.parentElement;
        }
        el.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    });
  }

  function renderEvidenceChip(ev: Evidence, idx: number, prefix = "ev") {
    if (ev.kind === "photo") {
      const info = photoByFile.get(ev.file);
      const label = formatPhotoShortLabel(ev.file, photoByFile, slotTitleById);
      return (
        <button
          key={`${prefix}-photo-${ev.file}-${idx}`}
          type="button"
          className="chip chip-photo"
          onClick={() => openPhotoPreview(ev.file)}
        >
          <img
            src={photoUrl(apiBase, visit.visitId, ev.file)}
            alt=""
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
  }

  function renderItemBody(item: ChecklistItem) {
    if (item.type === "Title") {
      return <h3 className="item-title-heading">{item.title}</h3>;
    }

    if (item.type === "Description") {
      return (
        <div className="item-description-box">
          <strong>{item.title}</strong>
          {item.description && <p>{item.description}</p>}
        </div>
      );
    }

    if (item.type === "Signature") {
      const signer =
        "signingPersonType" in item && item.signingPersonType
          ? item.signingPersonType
          : "Person";
      return (
        <div className="item-signature">
          <span>{item.title}</span>
          <span className="pill pill-warn">
            Not signed yet · {signer === "Customer" ? "homeowner" : "consultant"} signs in
            Reonic's app
          </span>
        </div>
      );
    }

    if (!isFillable(item)) {
      return (
        <div className="item-unknown">
          <span>{item.title ?? item.type}</span>
        </div>
      );
    }

    const res = item.result;
    const status: ItemStatus = res?.status ?? "missing";
    const confidencePct = res ? Math.round(res.confidence * 100) : 0;
    const isSaving = Boolean(savingItems[item.id]);

    return (
      <div className="item-fillable">
        <div className="item-header">
          <div className="item-title-wrap">
            <span className="item-title">
              {item.title}
              {"required" in item && item.required && (
                <span className="req-asterisk" aria-hidden="true">
                  {" "}
                  *
                </span>
              )}
            </span>
            {"required" in item && item.required && (
              <span className="visually-hidden">(required)</span>
            )}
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
              return (
                <div key={part.id} className="photo-slot">
                  <div className="slot-head">
                    <span className="slot-title">{part.title}</span>
                    {part.required && <span className="req-tag">Required</span>}
                  </div>
                  {files.length === 0 ? (
                    <p className="empty-text">No photo assigned</p>
                  ) : (
                    <div className="slot-thumbs">
                      {files.map((file) => {
                        const info = photoByFile.get(file);
                        return (
                          <button
                            key={file}
                            type="button"
                            className="thumb-btn"
                            onClick={() => openPhotoPreview(file)}
                          >
                            <img
                              src={photoUrl(apiBase, visit.visitId, file)}
                              alt={info?.shows ?? file}
                              loading="lazy"
                            />
                            <span className="thumb-caption">
                              {info && info.quality !== "ok" && (
                                <span
                                  className={`quality-tag quality-${info.quality}`}
                                >
                                  {info.quality}
                                </span>
                              )}
                              <span>{info?.shows ?? file}</span>
                            </span>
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
          <div className="evidence-row" aria-label="Evidence">
            {res.evidence.map((ev, idx) =>
              renderEvidenceChip(ev, idx, `item-${item.id}`)
            )}
          </div>
        )}
      </div>
    );
  }

  const visibleBlocks = useMemo(() => {
    return visit.checklist.blocks
      .map((block, bIdx) => {
        const segments = block.segments
          .map((seg, sIdx) => ({
            seg,
            sIdx,
            domId: `seg-${bIdx}-${sIdx}`,
            items: seg.items.filter((item) => {
              if (filter === "all") return true;
              return isFillable(item) && item.result?.status === filter;
            }),
          }))
          .filter(({ items }) => items.length > 0);
        return { block, bIdx, segments };
      })
      .filter(({ segments }) => segments.length > 0);
  }, [visit.checklist.blocks, filter]);

  const outlineBlocks = useMemo(() => {
    return visit.checklist.blocks.map((block, bIdx) => ({
      name: block.name,
      color: block.backgroundColor || "#2563eb",
      bIdx,
      segments: block.segments.map((seg, sIdx) => {
        let fillable = 0;
        let filled = 0;
        let attention = 0;
        for (const item of seg.items) {
          if (!isFillable(item) || !item.result) continue;
          fillable += 1;
          if (item.result.status === "filled") {
            filled += 1;
          } else if (
            item.result.status === "conflict" ||
            item.result.status === "needs_human" ||
            (item.result.status === "missing" &&
              (("required" in item && item.required) ||
                ("parts" in item &&
                  item.parts.some((p) => "required" in p && p.required))))
          ) {
            attention += 1;
          }
        }
        const state: "complete" | "attention" | "empty" =
          fillable > 0 && filled === fillable
            ? "complete"
            : attention > 0
              ? "attention"
              : "empty";
        return {
          name: seg.name,
          code: `${bIdx + 1}.${sIdx + 1}`,
          domId: `seg-${bIdx}-${sIdx}`,
          filled,
          fillable,
          state,
        };
      }),
    }));
  }, [visit.checklist.blocks]);

  const completionPct =
    totalFillable > 0 ? Math.round((counts.filled / totalFillable) * 100) : 0;

  return (
    <div className="visit-layout">
      {/* Summary & status filter bar */}
      <section className="card summary-card" aria-label="Checklist summary">
        <div className="summary-top">
          <div className="summary-meta">
            <span className="meta-chip">
              Visit <strong>{visit.visitId}</strong>
            </span>
            <span className="meta-chip">
              Completion <strong>{completionPct}%</strong> ({counts.filled}/
              {totalFillable})
            </span>
            <span className="meta-chip">
              Photos <strong>{visit.photos.length}</strong>
            </span>
            <span className="meta-chip">
              Flags <strong>{visit.flags.length}</strong>
            </span>
          </div>
          {counts.missing > 0 && (
            <span className="missing-counter-pill">
              {counts.missing} missing item{counts.missing === 1 ? "" : "s"}
            </span>
          )}
        </div>

        <div
          className="filter-row"
          role="group"
          aria-label="Filter items by status"
        >
          {(
            [
              ["all", `All (${totalFillable})`],
              ["conflict", `Conflict (${counts.conflict})`],
              ["needs_human", `Needs review (${counts.needs_human})`],
              ["missing", `Missing (${counts.missing})`],
              ["filled", `Filled (${counts.filled})`],
            ] as [StatusFilter, string][]
          ).map(([key, label]) => (
            <button
              key={key}
              type="button"
              className={filter === key ? "filter-btn active" : "filter-btn"}
              aria-pressed={filter === key}
              onClick={() => setFilter(key)}
            >
              {label}
            </button>
          ))}
        </div>
      </section>

      {/* Handoff workflow bar: "Who can start now" */}
      {visit.handoff && visit.handoff.length > 0 && (
        <HandoffPanel
          handoff={visit.handoff}
          itemTitleById={itemTitleById}
          disabled={disabled}
          onJumpToItem={jumpToItem}
          onAskHomeowner={onAskHomeowner}
        />
      )}

      {/* Flags panel with evidence chips */}
      <section className="card flags-card" aria-labelledby="flags-heading">
        <div className="section-head">
          <h2 id="flags-heading">Flags ({visit.flags.length})</h2>
          {!disabled && (
            <button
              type="button"
              className="btn-primary btn-ask-homeowner"
              disabled={draftingSms}
              onClick={() => {
                void onAskHomeowner();
              }}
            >
              {draftingSms ? "Drafting SMS…" : "Ask homeowner (SMS)"}
            </button>
          )}
        </div>
        {lastSms && (
          <p className="sms-sent-banner" role="status">
            SMS sent via Vonage (ID: <code>{lastSms.messageId || "accepted"}</code>) — “
            {lastSms.message}”
          </p>
        )}
        {visit.flags.length === 0 ? (
          <p className="empty-text">No flags raised for this visit.</p>
        ) : (
          <ul className="flag-list">
            {visit.flags.map((flag, idx) => (
              <li
                key={`${flag.level}-${idx}`}
                className={`flag-row flag-${flag.level}`}
              >
                <span className={`flag-badge flag-badge-${flag.level}`}>
                  {flag.level}
                </span>
                <div className="flag-content">
                  <p className="flag-text">{flag.text}</p>
                  {flag.evidence && flag.evidence.length > 0 && (
                    <div
                      className="evidence-row flag-evidence"
                      aria-label="Flag evidence"
                    >
                      {flag.evidence.map((ev, eIdx) =>
                        renderEvidenceChip(ev, eIdx, `flag-${idx}`)
                      )}
                    </div>
                  )}
                  {(flag.itemIds.length > 0 || flag.source) && (
                    <div className="flag-links">
                      {flag.itemIds.map((iid) => (
                        <button
                          key={iid}
                          type="button"
                          className="jump-link"
                          onClick={() => jumpToItem(iid)}
                        >
                          {itemTitleById.get(iid) ?? iid}
                        </button>
                      ))}
                      {flag.source && (
                        <a
                          href={flag.source}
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
            ))}
          </ul>
        )}
      </section>

      {/* Triaged photos gallery + incremental add-photo control */}
      {(visit.photos.length > 0 || !disabled) && (
        <section className="card photos-card" aria-labelledby="photos-heading">
          <div className="section-head">
            <h2 id="photos-heading">Triaged Photos ({visit.photos.length})</h2>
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
                  photoByFile,
                  slotTitleById
                );
                return (
                  <button
                    key={photo.file}
                    type="button"
                    className="photo-tile"
                    onClick={() => setPreviewPhoto(photo)}
                  >
                    <img
                      src={photoUrl(apiBase, visit.visitId, photo.file)}
                      alt={photo.shows}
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

      {/* Reonic 2-column checklist workspace: outline sidebar + Block -> Segment -> Item tree */}
      <section className="checklist-workspace" aria-labelledby="checklist-heading">
        <aside className="card checklist-outline" aria-label="Checklist sections">
          <div className="outline-head">
            <span className="outline-title">Sections</span>
            <span className="pill pill-muted">{completionPct}%</span>
          </div>
          <ol className="outline-blocks">
            {outlineBlocks.map((blk) => (
              <li key={`${blk.name}-${blk.bIdx}`} className="outline-block-item">
                <span className="outline-block-name">
                  <span
                    className="outline-color-dot"
                    style={{ background: blk.color }}
                    aria-hidden="true"
                  />
                  {blk.name}
                </span>
                <ul className="outline-segments">
                  {blk.segments.map((seg) => (
                    <li key={seg.domId}>
                      <button
                        type="button"
                        className="outline-seg-btn"
                        onClick={() => jumpToSegment(seg.domId)}
                      >
                        <span className="outline-seg-code">{seg.code}</span>
                        <span className="outline-seg-label">{seg.name}</span>
                        <span
                          className={`outline-ring outline-ring-${seg.state}`}
                          title={`${seg.filled}/${seg.fillable} filled`}
                          aria-label={`${seg.filled} of ${seg.fillable} filled`}
                        />
                      </button>
                    </li>
                  ))}
                </ul>
              </li>
            ))}
          </ol>
        </aside>

        <div className="checklist-tree">
          <div className="section-head checklist-tree-head">
            <h2 id="checklist-heading" className="tree-heading">
              Checklist
            </h2>
            {filter !== "all" && (
              <button
                type="button"
                className="btn-ghost"
                onClick={() => setFilter("all")}
              >
                Clear filter
              </button>
            )}
          </div>

          {visibleBlocks.length === 0 ? (
            <div className="card empty-state-card">
              <p className="empty-state-title">
                No checklist items match “{STATUS_LABELS[filter as ItemStatus] ?? filter}”.
              </p>
              <p className="empty-text">
                Switch back to view all {totalFillable} checklist items.
              </p>
              <button
                type="button"
                className="btn-secondary"
                onClick={() => setFilter("all")}
              >
                Show all items
              </button>
            </div>
          ) : (
            visibleBlocks.map(({ block, bIdx, segments }) => (
              <details
                key={`${block.name}-${bIdx}`}
                className="tree-block"
                open
                style={{
                  borderLeftColor: block.backgroundColor || "#2563eb",
                }}
              >
                <summary className="block-summary">
                  <span className="block-index">{bIdx + 1}</span>
                  <span className="block-name">{block.name}</span>
                  <span className="pill pill-muted">
                    {segments.reduce((acc, s) => acc + s.items.length, 0)} items
                  </span>
                </summary>

                <div className="block-body">
                  {segments.map(({ seg, sIdx, domId, items }) => (
                    <details
                      key={domId}
                      id={domId}
                      className="tree-segment"
                      open
                    >
                      <summary className="segment-summary">
                        <span
                          className="segment-index"
                          style={{
                            background: block.backgroundColor || "#2563eb",
                          }}
                        >
                          {bIdx + 1}.{sIdx + 1}
                        </span>
                        <span className="segment-name">{seg.name}</span>
                        <span className="pill pill-muted">{items.length}</span>
                      </summary>

                      <div className="segment-items">
                        {items.map((item) => (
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
                    </details>
                  ))}
                </div>
              </details>
            ))
          )}
        </div>
      </section>

      {/* Native modal lightbox dialog following modern-web-guidance (dialog + light-dismiss-a-dialog) */}
      <dialog
        ref={dialogRef}
        className="photo-dialog"
        aria-labelledby={dialogTitleId}
        {...({ closedby: "any" } as Record<string, string>)}
      >
        {previewPhoto && (
          <div className="dialog-inner">
            <div className="dialog-head">
              <h1 id={dialogTitleId} className="dialog-title">
                {formatPhotoShortLabel(
                  previewPhoto.file,
                  photoByFile,
                  slotTitleById
                )}
              </h1>
              <form method="dialog">
                <button type="submit" className="btn-secondary" autoFocus>
                  Close
                </button>
              </form>
            </div>
            <img
              className="dialog-img"
              src={photoUrl(apiBase, visit.visitId, previewPhoto.file)}
              alt={previewPhoto.shows}
            />
            <div className="dialog-meta">
              <span className={`quality-tag quality-${previewPhoto.quality}`}>
                quality: {previewPhoto.quality}
              </span>
              <p>{previewPhoto.shows}</p>
            </div>
          </div>
        )}
      </dialog>
    </div>
  );
}
