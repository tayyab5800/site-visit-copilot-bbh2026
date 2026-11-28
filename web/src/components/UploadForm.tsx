import { useState, type FormEvent } from "react";

export function UploadForm() {
  const [photoCount, setPhotoCount] = useState(0);
  const [transcriptName, setTranscriptName] = useState<string>("");
  const [checklistName, setChecklistName] = useState<string>("");
  const [notice, setNotice] = useState<string>("");

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setNotice(
      "Upload submission is a UI skeleton in T7 and will be wired to POST /visits in T11. Viewing /visits/sample below."
    );
  }

  return (
    <section className="card upload-card" aria-labelledby="upload-heading">
      <div className="section-head">
        <h2 id="upload-heading">New Site Visit</h2>
        <span className="pill pill-muted">Not wired yet (T11)</span>
      </div>
      <form className="upload-form" onSubmit={handleSubmit}>
        <label className="field">
          <span className="field-label">Site photos (any angle)</span>
          <input
            type="file"
            accept="image/*"
            multiple
            onChange={(e) => setPhotoCount(e.target.files?.length ?? 0)}
          />
          <span className="field-hint">
            {photoCount > 0 ? `${photoCount} photo(s) selected` : "JPEG / PNG site photos"}
          </span>
        </label>

        <label className="field">
          <span className="field-label">Meeting transcript or voice note</span>
          <input
            type="file"
            accept=".json,application/json,audio/*"
            onChange={(e) => setTranscriptName(e.target.files?.[0]?.name ?? "")}
          />
          <span className="field-hint">
            {transcriptName ? transcriptName : "Transcript JSON or audio clip"}
          </span>
        </label>

        <label className="field">
          <span className="field-label">Checklist template (optional)</span>
          <input
            type="file"
            accept=".json,application/json"
            onChange={(e) => setChecklistName(e.target.files?.[0]?.name ?? "")}
          />
          <span className="field-hint">
            {checklistName ? checklistName : "Defaults to server checklist template"}
          </span>
        </label>

        <div className="upload-actions">
          <button type="submit" className="btn-primary">
            Analyze Visit
          </button>
        </div>
      </form>
      {notice && (
        <p className="notice" role="status">
          {notice}
        </p>
      )}
    </section>
  );
}
