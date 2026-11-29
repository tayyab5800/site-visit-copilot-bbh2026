import { useId, useRef, useState, type FormEvent } from "react";

type Props = {
  onSubmitVisit: (formData: FormData) => Promise<void>;
  analyzing: boolean;
  elapsedSeconds: number;
  statusMessage: string | null;
  errorMessage: string | null;
};

export function UploadForm({
  onSubmitVisit,
  analyzing,
  elapsedSeconds,
  statusMessage,
  errorMessage,
}: Props) {
  const [photoFiles, setPhotoFiles] = useState<File[]>([]);
  const [transcriptFile, setTranscriptFile] = useState<File | null>(null);
  const [audioFile, setAudioFile] = useState<File | null>(null);
  const [checklistFile, setChecklistFile] = useState<File | null>(null);
  const [validationMsg, setValidationMsg] = useState<string | null>(null);

  const photosInputRef = useRef<HTMLInputElement | null>(null);
  const headingId = useId();
  const photosId = useId();
  const transcriptId = useId();
  const audioId = useId();
  const checklistId = useId();

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (analyzing) return;

    if (photoFiles.length === 0 && !transcriptFile && !audioFile) {
      setValidationMsg(
        "Select at least one site photo, a transcript JSON, or a voice note audio file before analyzing."
      );
      photosInputRef.current?.focus();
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

  return (
    <section className="card upload-card" aria-labelledby={headingId}>
      <div className="section-head">
        <h2 id={headingId}>New Site Visit</h2>
        <span className={analyzing ? "pill pill-warn" : "pill pill-ok"}>
          {analyzing ? `Analyzing (${elapsedSeconds}s)…` : "POST /visits"}
        </span>
      </div>

      <form
        className="upload-form"
        method="post"
        aria-labelledby={headingId}
        onSubmit={handleSubmit}
      >
        <div className="field">
          <label className="field-label" htmlFor={photosId}>
            Site photos (any angle)
          </label>
          <input
            ref={photosInputRef}
            id={photosId}
            name="photos"
            type="file"
            accept="image/*"
            multiple
            disabled={analyzing}
            aria-invalid={validationMsg ? "true" : undefined}
            onChange={(e) => {
              setPhotoFiles(Array.from(e.target.files ?? []));
              setValidationMsg(null);
            }}
          />
          <span className="field-hint">
            {photoFiles.length > 0
              ? `${photoFiles.length} photo(s) selected`
              : "JPEG / PNG site photos"}
          </span>
        </div>

        <div className="field">
          <label className="field-label" htmlFor={transcriptId}>
            Meeting transcript JSON
          </label>
          <input
            id={transcriptId}
            name="transcript"
            type="file"
            accept=".json,application/json"
            disabled={analyzing}
            onChange={(e) => {
              setTranscriptFile(e.target.files?.[0] ?? null);
              setValidationMsg(null);
            }}
          />
          <span className="field-hint">
            {transcriptFile ? transcriptFile.name : "Transcript JSON ({ segments: [...] })"}
          </span>
        </div>

        <div className="field">
          <label className="field-label" htmlFor={audioId}>
            Voice note (audio)
          </label>
          <input
            id={audioId}
            name="audio"
            type="file"
            accept="audio/*,.wav,.mp3,.m4a,.ogg,.webm"
            disabled={analyzing}
            onChange={(e) => {
              setAudioFile(e.target.files?.[0] ?? null);
              setValidationMsg(null);
            }}
          />
          <span className="field-hint">
            {audioFile
              ? audioFile.name
              : "WAV / MP3 / M4A / WebM via Gradium STT"}
          </span>
        </div>

        <div className="field">
          <label className="field-label" htmlFor={checklistId}>
            Checklist template (optional)
          </label>
          <input
            id={checklistId}
            name="checklist"
            type="file"
            accept=".json,application/json"
            disabled={analyzing}
            onChange={(e) => setChecklistFile(e.target.files?.[0] ?? null)}
          />
          <span className="field-hint">
            {checklistFile
              ? checklistFile.name
              : "Defaults to server checklist template"}
          </span>
        </div>

        <div className="upload-actions">
          <button type="submit" className="btn-primary" disabled={analyzing}>
            {analyzing ? "Analyzing…" : "Analyze Visit"}
          </button>
        </div>
      </form>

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
              `Running photo triage and transcript extraction (${elapsedSeconds}s elapsed)…`}
          </span>
        </div>
      )}

      {!analyzing && statusMessage && (
        <p className="notice" role="status" aria-live="polite">
          {statusMessage}
        </p>
      )}

      {errorMessage && (
        <p className="notice notice-error" role="alert">
          {errorMessage}
        </p>
      )}
    </section>
  );
}
