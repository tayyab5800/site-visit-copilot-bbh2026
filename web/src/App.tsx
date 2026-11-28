import { useCallback, useEffect, useState } from "react";
import { ChecklistView } from "./components/ChecklistView";
import { UploadForm } from "./components/UploadForm";
import { FALLBACK_MOCK_VISIT } from "./mock";
import type { VisitResult } from "./types";

const API_BASE =
  (import.meta.env.VITE_API_BASE as string | undefined)?.replace(/\/+$/, "") ||
  "http://localhost:8000";

export function App() {
  const [visit, setVisit] = useState<VisitResult | null>(null);
  const [loading, setLoading] = useState(true);
  const [usingFallback, setUsingFallback] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const loadSample = useCallback(async () => {
    setLoading(true);
    setErrorMsg(null);
    try {
      const res = await fetch(`${API_BASE}/visits/sample`);
      if (!res.ok) {
        throw new Error(`HTTP ${res.status}`);
      }
      const data = (await res.json()) as VisitResult;
      setVisit(data);
      setUsingFallback(false);
    } catch (err) {
      const reason = err instanceof Error ? err.message : "network error";
      setErrorMsg(
        `Could not reach ${API_BASE}/visits/sample (${reason}). Showing offline fallback mock.`
      );
      setVisit(FALLBACK_MOCK_VISIT);
      setUsingFallback(true);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadSample();
  }, [loadSample]);

  return (
    <div className="app-shell">
      <header className="app-header">
        <div>
          <h1>Site Visit Copilot</h1>
          <p className="subtitle">
            Automated site-visit checklist, grounded evidence, and risk flags
          </p>
        </div>
        <div className="header-actions">
          <span className={usingFallback ? "pill pill-warn" : "pill pill-ok"}>
            {usingFallback ? "Offline mock" : `Live API (${API_BASE})`}
          </span>
          <button type="button" className="btn-secondary" onClick={loadSample}>
            Reload sample
          </button>
        </div>
      </header>

      <main className="app-main">
        <UploadForm />

        {errorMsg && (
          <div className="banner-warn" role="alert">
            <span>{errorMsg}</span>
            <button type="button" className="btn-secondary" onClick={loadSample}>
              Retry
            </button>
          </div>
        )}

        {loading && !visit ? (
          <section className="card">
            <p>Loading visit from {API_BASE}/visits/sample…</p>
          </section>
        ) : (
          visit && <ChecklistView visit={visit} apiBase={API_BASE} />
        )}
      </main>
    </div>
  );
}

export default App;
