import {
  useEffect,
  useId,
  useRef,
  useState,
  type DragEvent,
  type FormEvent,
} from "react";

type Props = {
  open: boolean;
  onClose: () => void;
  onSubmitVisit: (formData: FormData) => Promise<void>;
  analyzing: boolean;
  elapsedSeconds: number;
  statusMessage: string | null;
  errorMessage: string | null;
};

function isImageFile(file: File): boolean {
  if (file.type.startsWith("image/")) return true;
  return /\.(jpe?g|png|webp|heic|heif)$/i.test(file.name);
}

function isAudioFile(file: File): boolean {
  if (file.type.startsWith("audio/")) return true;
  return /\.(wav|mp3|m4a|ogg|webm|flac|aiff)$/i.test(file.name);
}

function isJsonFile(file: File): boolean {
  return file.type === "application/json" || /\.json$/i.test(file.name);
}

export function IntakeDrawer({
  open,
  onClose,
  onSubmitVisit,
  analyzing,
  elapsedSeconds,
  statusMessage,
  errorMessage,
}: Props) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const sheetRef = useRef<HTMLDivElement | null>(null);
  const pressedOutsideRef = useRef(false);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const titleId = useId();
  const dropInputId = useId();
  const checklistInputId = useId();

  const [photoFiles, setPhotoFiles] = useState<File[]>([]);
  const [transcriptFile, setTranscriptFile] = useState<File | null>(null);
  const [audioFile, setAudioFile] = useState<File | null>(null);
  const [checklistFile, setChecklistFile] = useState<File | null>(null);
  const [isDragging, setIsDragging] = useState(false);
  const [validationMsg, setValidationMsg] = useState<string | null>(null);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (open) {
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
    const handleCancel = (event: Event) => {
      if (analyzing) {
        event.preventDefault();
      }
    };
    dialog.addEventListener("close", handleClose);
    dialog.addEventListener("cancel", handleCancel);
    return () => {
      dialog.removeEventListener("close", handleClose);
      dialog.removeEventListener("cancel", handleCancel);
    };
  }, [onClose, analyzing]);

  function ingestFiles(files: File[]) {
    if (files.length === 0) return;
    const nextPhotos: File[] = [];
    let nextTranscript: File | null = null;
    let nextAudio: File | null = null;
    const ignored: string[] = [];

    for (const file of files) {
      if (isImageFile(file)) {
        nextPhotos.push(file);
      } else if (isAudioFile(file)) {
        nextAudio = file;
      } else if (isJsonFile(file)) {
        nextTranscript = file;
      } else {
        ignored.push(file.name);
      }
    }

    if (nextPhotos.length > 0) {
      setPhotoFiles((prev) => {
        const seen = new Set(prev.map((f) => `${f.name}:${f.size}`));
        const merged = [...prev];
        for (const f of nextPhotos) {
          const key = `${f.name}:${f.size}`;
          if (!seen.has(key)) {
            seen.add(key);
            merged.push(f);
          }
        }
        return merged;
      });
    }
    if (nextTranscript) setTranscriptFile(nextTranscript);
    if (nextAudio) setAudioFile(nextAudio);

    if (ignored.length > 0) {
      setValidationMsg(
        `Skipped unsupported file(s): ${ignored.join(", ")}. Add photos, a transcript JSON, or a voice note.`
      );
    } else {
      setValidationMsg(null);
    }
  }

  function handleDrop(event: DragEvent<HTMLDivElement>) {
    event.preventDefault();
    setIsDragging(false);
    if (analyzing) return;
    ingestFiles(Array.from(event.dataTransfer.files ?? []));
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (analyzing) return;

    if (photoFiles.length === 0 && !transcriptFile && !audioFile) {
      setValidationMsg(
        "Drop or choose at least one site photo, a meeting transcript, or a voice note."
      );
      fileInputRef.current?.focus();
      return;
    }

    setValidationMsg(null);
    const formData = new FormData();
    for (const file of photoFiles) {
      formData.append("photos", file);
    }
    if (transcriptFile) {
      formData.append("transcript", transcriptFile);
    }
    if (audioFile) {
      formData.append("audio", audioFile);
    }
    if (checklistFile) {
      formData.append("checklist", checklistFile);
    }

    await onSubmitVisit(formData);
  }

  const totalSelected =
    photoFiles.length + (transcriptFile ? 1 : 0) + (audioFile ? 1 : 0);

  return (
    <dialog
      ref={dialogRef}
      id="intake-drawer"
      className="intake-drawer-dialog"
      aria-labelledby={titleId}
      onPointerDown={(event) => {
        if (analyzing) return;
        const sheet = sheetRef.current;
        pressedOutsideRef.current = Boolean(
          sheet && !sheet.contains(event.target as Node)
        );
      }}
      onPointerUp={(event) => {
        if (analyzing) return;
        const sheet = sheetRef.current;
        if (
          pressedOutsideRef.current &&
          sheet &&
          !sheet.contains(event.target as Node)
        ) {
          onClose();
        }
        pressedOutsideRef.current = false;
      }}
    >
      <div ref={sheetRef} className="intake-drawer-sheet">
        <div className="drawer-head">
          <div>
            <span className="drawer-eyebrow">New site visit</span>
            <h1 id={titleId} className="drawer-title">
              Incoming from Reonic Mobile App + Meeting AI
            </h1>
          </div>
          <button
            type="button"
            className="btn-secondary"
            disabled={analyzing}
            autoFocus
            onClick={onClose}
          >
            Close
          </button>
        </div>

        <p className="drawer-lead">
          Drop site photos, a meeting transcript, or an optional voice note in
          one step. Copilot sorts every file by type, fills the checklist with
          proof, and flags what needs your eyes.
        </p>

        <form className="drawer-form" onSubmit={handleSubmit}>
          <div
            className={
              isDragging ? "unified-dropzone is-dragging" : "unified-dropzone"
            }
            onDragOver={(e) => {
              e.preventDefault();
              if (!analyzing) setIsDragging(true);
            }}
            onDragLeave={() => setIsDragging(false)}
            onDrop={handleDrop}
          >
            <input
              ref={fileInputRef}
              id={dropInputId}
              name="visitFiles"
              type="file"
              className="visually-hidden"
              accept="image/*,.json,application/json,audio/*,.wav,.mp3,.m4a,.ogg,.webm"
              multiple
              disabled={analyzing}
              onChange={(e) => {
                ingestFiles(Array.from(e.target.files ?? []));
                e.target.value = "";
              }}
            />
            <p className="dropzone-headline">
              Drop photos, meeting transcript, or voice note here
            </p>
            <p className="dropzone-hint">
              Photos (JPEG, PNG, WebP, HEIC) · Meeting transcript (.json) ·
              Voice note (WAV, MP3, M4A)
            </p>
            <label htmlFor={dropInputId} className="btn-secondary dropzone-btn">
              Choose files
            </label>
          </div>

          {totalSelected > 0 && (
            <div className="sorted-files-box" aria-label="Selected files by type">
              {photoFiles.length > 0 && (
                <div className="sorted-group">
                  <div className="sorted-group-head">
                    <span className="sorted-group-title">
                      Site photos ({photoFiles.length})
                    </span>
                    <button
                      type="button"
                      className="btn-ghost"
                      disabled={analyzing}
                      onClick={() => setPhotoFiles([])}
                    >
                      Clear photos
                    </button>
                  </div>
                  <ul className="file-chip-list">
                    {photoFiles.map((file, idx) => (
                      <li key={`${file.name}-${idx}`} className="file-chip">
                        <span className="file-chip-name">{file.name}</span>
                        <button
                          type="button"
                          className="file-chip-remove"
                          aria-label={`Remove photo ${file.name}`}
                          disabled={analyzing}
                          onClick={() =>
                            setPhotoFiles((prev) =>
                              prev.filter((_, i) => i !== idx)
                            )
                          }
                        >
                          ×
                        </button>
                      </li>
                    ))}
                  </ul>
                </div>
              )}

              {transcriptFile && (
                <div className="sorted-group">
                  <span className="sorted-group-title">Meeting transcript</span>
                  <ul className="file-chip-list">
                    <li className="file-chip">
                      <span className="file-chip-name">
                        {transcriptFile.name}
                      </span>
                      <button
                        type="button"
                        className="file-chip-remove"
                        aria-label={`Remove transcript ${transcriptFile.name}`}
                        disabled={analyzing}
                        onClick={() => setTranscriptFile(null)}
                      >
                        ×
                      </button>
                    </li>
                  </ul>
                </div>
              )}

              {audioFile && (
                <div className="sorted-group">
                  <span className="sorted-group-title">
                    Voice note (transcribed automatically)
                  </span>
                  <ul className="file-chip-list">
                    <li className="file-chip">
                      <span className="file-chip-name">{audioFile.name}</span>
                      <button
                        type="button"
                        className="file-chip-remove"
                        aria-label={`Remove voice note ${audioFile.name}`}
                        disabled={analyzing}
                        onClick={() => setAudioFile(null)}
                      >
                        ×
                      </button>
                    </li>
                  </ul>
                </div>
              )}
            </div>
          )}

          <details className="advanced-disclosure">
            <summary className="advanced-summary">
              Advanced: custom checklist template
            </summary>
            <div className="advanced-body">
              <label className="field-label" htmlFor={checklistInputId}>
                Checklist JSON (optional)
              </label>
              <input
                id={checklistInputId}
                name="checklist"
                type="file"
                accept=".json,application/json"
                disabled={analyzing}
                onChange={(e) => setChecklistFile(e.target.files?.[0] ?? null)}
              />
              <span className="field-hint">
                {checklistFile
                  ? `Using ${checklistFile.name}`
                  : "Leave blank to use the standard residential PV & heat pump checklist."}
              </span>
              {checklistFile && (
                <button
                  type="button"
                  className="btn-ghost"
                  disabled={analyzing}
                  onClick={() => setChecklistFile(null)}
                >
                  Remove custom checklist
                </button>
              )}
            </div>
          </details>

          {validationMsg && (
            <p className="notice notice-error" role="alert">
              {validationMsg}
            </p>
          )}

          {analyzing && (
            <div className="progress-box" role="status" aria-live="polite">
              <progress aria-label="Analyzing site visit" />
              <span>
                {statusMessage ??
                  `Triaging site photos and extracting transcript facts (${elapsedSeconds}s)…`}
              </span>
            </div>
          )}

          {!analyzing && statusMessage && (
            <p className="notice notice-ok" role="status" aria-live="polite">
              {statusMessage}
            </p>
          )}

          {errorMessage && (
            <p className="notice notice-error" role="alert">
              {errorMessage}
            </p>
          )}

          <div className="drawer-footer">
            <button
              type="button"
              className="btn-secondary"
              disabled={analyzing}
              onClick={onClose}
            >
              Cancel
            </button>
            <button
              type="submit"
              className="btn-primary"
              disabled={analyzing}
            >
              {analyzing
                ? `Analyzing (${elapsedSeconds}s)…`
                : "Analyze site visit"}
            </button>
          </div>
        </form>
      </div>
    </dialog>
  );
}
