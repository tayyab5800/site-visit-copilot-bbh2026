import { useCallback, useEffect, useRef, useState } from "react";
import { AskHomeownerDialog } from "./components/AskHomeownerDialog";
import { ChecklistView } from "./components/ChecklistView";
import { UploadForm } from "./components/UploadForm";
import { FALLBACK_MOCK_VISIT } from "./mock";
import type { SmsDraft, SmsSentResult, VisitResult } from "./types";

const API_BASE =
  (import.meta.env.VITE_API_BASE as string | undefined)?.replace(/\/+$/, "") ||
  "http://localhost:8000";

const POLL_INTERVAL_MS = 1500;

async function readErrorDetail(res: Response): Promise<string> {
  try {
    const data = (await res.json()) as { detail?: string };
    if (data && typeof data.detail === "string") {
      return data.detail;
    }
  } catch {
    // Ignore JSON parse errors and fall back to status text
  }
  return `HTTP ${res.status}`;
}

export function App() {
  const [visit, setVisit] = useState<VisitResult | null>(null);
  const [loading, setLoading] = useState(true);
  const [usingFallback, setUsingFallback] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const [analyzing, setAnalyzing] = useState(false);
  const [elapsedSeconds, setElapsedSeconds] = useState(0);
  const [uploadStatus, setUploadStatus] = useState<string | null>(null);
  const [uploadError, setUploadError] = useState<string | null>(null);

  const [savingItems, setSavingItems] = useState<Record<string, boolean>>({});
  const [addingPhoto, setAddingPhoto] = useState(false);
  const [liveNotice, setLiveNotice] = useState<string | null>(null);

  const [draftingSms, setDraftingSms] = useState(false);
  const [smsDraft, setSmsDraft] = useState<SmsDraft | null>(null);
  const [sendingSms, setSendingSms] = useState(false);
  const [smsError, setSmsError] = useState<string | null>(null);
  const [dialogSentSms, setDialogSentSms] = useState<SmsSentResult | null>(
    null
  );
  const [lastSms, setLastSms] = useState<SmsSentResult | null>(null);

  const pollAbortRef = useRef<AbortController | null>(null);

  const stopPolling = useCallback(() => {
    if (pollAbortRef.current) {
      pollAbortRef.current.abort();
      pollAbortRef.current = null;
    }
  }, []);

  useEffect(() => {
    return () => {
      stopPolling();
    };
  }, [stopPolling]);

  useEffect(() => {
    if (!analyzing) return;
    setElapsedSeconds(0);
    const id = window.setInterval(() => {
      setElapsedSeconds((prev) => prev + 1);
    }, 1000);
    return () => window.clearInterval(id);
  }, [analyzing]);

  const loadSample = useCallback(async () => {
    stopPolling();
    setAnalyzing(false);
    setUploadStatus(null);
    setUploadError(null);
    setLoading(true);
    setErrorMsg(null);
    try {
      const res = await fetch(`${API_BASE}/visits/sample`);
      if (!res.ok) {
        throw new Error(await readErrorDetail(res));
      }
      const data = (await res.json()) as VisitResult;
      setVisit(data);
      setUsingFallback(false);
      setSmsDraft(null);
      setDialogSentSms(null);
      setLastSms(null);
      setSmsError(null);
      setLiveNotice("Loaded cached sample visit.");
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
  }, [stopPolling]);

  useEffect(() => {
    void loadSample();
  }, [loadSample]);

  const handleSubmitVisit = useCallback(
    async (formData: FormData) => {
      stopPolling();
      const controller = new AbortController();
      pollAbortRef.current = controller;

      setAnalyzing(true);
      setUploadError(null);
      setErrorMsg(null);
      setUploadStatus("Uploading files and starting site-visit analysis…");

      try {
        const postRes = await fetch(`${API_BASE}/visits`, {
          method: "POST",
          body: formData,
          signal: controller.signal,
        });
        if (!postRes.ok) {
          throw new Error(await readErrorDetail(postRes));
        }

        const initial = (await postRes.json()) as
          | VisitResult
          | { visitId: string; status: string };

        if ("checklist" in initial) {
          setVisit(initial);
          setUsingFallback(false);
          setSmsDraft(null);
          setDialogSentSms(null);
          setLastSms(null);
          setSmsError(null);
          setUploadStatus(`Visit ${initial.visitId} ready.`);
          setAnalyzing(false);
          return;
        }

        const visitId = initial.visitId;
        setUploadStatus(
          `Analyzing visit ${visitId.slice(0, 8)}… photo triage + transcript extraction running in background.`
        );

        while (!controller.signal.aborted) {
          await new Promise<void>((resolve) => {
            const timer = window.setTimeout(resolve, POLL_INTERVAL_MS);
            controller.signal.addEventListener(
              "abort",
              () => {
                window.clearTimeout(timer);
                resolve();
              },
              { once: true }
            );
          });
          if (controller.signal.aborted) return;

          const pollRes = await fetch(
            `${API_BASE}/visits/${encodeURIComponent(visitId)}`,
            { signal: controller.signal }
          );
          if (pollRes.status === 202) {
            continue;
          }
          if (!pollRes.ok) {
            throw new Error(await readErrorDetail(pollRes));
          }
          const completed = (await pollRes.json()) as VisitResult;
          setVisit(completed);
          setUsingFallback(false);
          setSmsDraft(null);
          setDialogSentSms(null);
          setLastSms(null);
          setSmsError(null);
          setUploadStatus(
            `Analysis complete (${completed.photos.length} photos, ${completed.flags.length} flags).`
          );
          setLiveNotice("New visit analysis complete.");
          setAnalyzing(false);
          return;
        }
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") {
          return;
        }
        const reason = err instanceof Error ? err.message : "network error";
        setUploadError(`Visit analysis failed: ${reason}`);
        setUploadStatus(null);
        setAnalyzing(false);
      } finally {
        if (pollAbortRef.current === controller) {
          pollAbortRef.current = null;
        }
      }
    },
    [stopPolling]
  );

  const handlePatchItem = useCallback(
    async (itemId: string, value: unknown) => {
      if (!visit || usingFallback) return;
      setSavingItems((prev) => ({ ...prev, [itemId]: true }));
      setErrorMsg(null);
      try {
        const res = await fetch(
          `${API_BASE}/visits/${encodeURIComponent(visit.visitId)}/items/${encodeURIComponent(itemId)}`,
          {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ value }),
          }
        );
        if (!res.ok) {
          throw new Error(await readErrorDetail(res));
        }
        const updated = (await res.json()) as VisitResult;
        setVisit(updated);
        setLiveNotice(
          `Saved installer override (${updated.flags.length} active flags).`
        );
      } catch (err) {
        const reason = err instanceof Error ? err.message : "network error";
        setErrorMsg(`Could not save change: ${reason}`);
      } finally {
        setSavingItems((prev) => {
          const next = { ...prev };
          delete next[itemId];
          return next;
        });
      }
    },
    [visit, usingFallback]
  );

  const handleAddPhotos = useCallback(
    async (files: File[]) => {
      if (!visit || usingFallback || files.length === 0) return;
      setAddingPhoto(true);
      setErrorMsg(null);
      try {
        const formData = new FormData();
        for (const f of files) {
          formData.append("photos", f);
        }
        const res = await fetch(
          `${API_BASE}/visits/${encodeURIComponent(visit.visitId)}/photos`,
          {
            method: "POST",
            body: formData,
          }
        );
        if (!res.ok) {
          throw new Error(await readErrorDetail(res));
        }
        const updated = (await res.json()) as VisitResult;
        setVisit(updated);
        setLiveNotice(
          `Added ${files.length} photo(s) and refreshed checklist (${updated.flags.length} active flags).`
        );
      } catch (err) {
        const reason = err instanceof Error ? err.message : "network error";
        setErrorMsg(`Could not add photo: ${reason}`);
      } finally {
        setAddingPhoto(false);
      }
    },
    [visit, usingFallback]
  );

  const handleAskHomeowner = useCallback(async () => {
    if (!visit || usingFallback) return;
    setDraftingSms(true);
    setErrorMsg(null);
    setSmsError(null);
    setDialogSentSms(null);
    try {
      const res = await fetch(
        `${API_BASE}/visits/${encodeURIComponent(visit.visitId)}/ask`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action: "draft" }),
        }
      );
      if (!res.ok) {
        throw new Error(await readErrorDetail(res));
      }
      const draft = (await res.json()) as SmsDraft;
      setSmsDraft(draft);
      setLiveNotice("Drafted homeowner follow-up SMS for review.");
    } catch (err) {
      const reason = err instanceof Error ? err.message : "network error";
      setErrorMsg(`Could not draft homeowner SMS: ${reason}`);
    } finally {
      setDraftingSms(false);
    }
  }, [visit, usingFallback]);

  const handleApproveSendSms = useCallback(
    async (message: string) => {
      if (!visit || usingFallback) return;
      setSendingSms(true);
      setSmsError(null);
      try {
        const res = await fetch(
          `${API_BASE}/visits/${encodeURIComponent(visit.visitId)}/ask`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ action: "send", message }),
          }
        );
        if (!res.ok) {
          throw new Error(await readErrorDetail(res));
        }
        const sent = (await res.json()) as SmsSentResult;
        setDialogSentSms(sent);
        setLastSms(sent);
        setLiveNotice("Approved SMS sent via Vonage.");
      } catch (err) {
        const reason = err instanceof Error ? err.message : "network error";
        setSmsError(`Could not send SMS: ${reason}`);
      } finally {
        setSendingSms(false);
      }
    },
    [visit, usingFallback]
  );

  const handleCloseSmsDialog = useCallback(() => {
    setSmsDraft(null);
    setDialogSentSms(null);
    setSmsError(null);
  }, []);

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
        <UploadForm
          onSubmitVisit={handleSubmitVisit}
          analyzing={analyzing}
          elapsedSeconds={elapsedSeconds}
          statusMessage={uploadStatus}
          errorMessage={uploadError}
        />

        {errorMsg && (
          <div className="banner-warn" role="alert">
            <span>{errorMsg}</span>
            <button
              type="button"
              className="btn-secondary"
              onClick={loadSample}
            >
              Retry
            </button>
          </div>
        )}

        <span className="visually-hidden" role="status" aria-live="polite">
          {liveNotice ?? ""}
        </span>

        {loading && !visit ? (
          <section className="card">
            <p>Loading visit from {API_BASE}/visits/sample…</p>
          </section>
        ) : (
          visit && (
            <ChecklistView
              visit={visit}
              apiBase={API_BASE}
              disabled={usingFallback}
              savingItems={savingItems}
              addingPhoto={addingPhoto}
              draftingSms={draftingSms}
              lastSms={lastSms}
              onPatchItem={handlePatchItem}
              onAddPhotos={handleAddPhotos}
              onAskHomeowner={handleAskHomeowner}
            />
          )
        )}
      </main>

      <AskHomeownerDialog
        draft={smsDraft}
        sending={sendingSms}
        sentResult={dialogSentSms}
        sendError={smsError}
        onApproveSend={handleApproveSendSms}
        onClose={handleCloseSmsDialog}
      />
    </div>
  );
}

export default App;
