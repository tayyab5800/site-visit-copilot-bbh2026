import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  ChecklistView,
  type SiteDocSelection,
} from "./components/ChecklistView";
import { IntakeDrawer } from "./components/IntakeDrawer";
import { LoginCard } from "./components/LoginCard";
import { SyncDialog } from "./components/SyncDialog";
import {
  HomeownerSmsTab,
  OfferExtrasTab,
  PlanSideNav,
  PlanningExistingTab,
  SimpleTeamTab,
} from "./components/TeamWorkspaceTabs";
import {
  WorkflowTabs,
  type WorkflowTabDef,
  type WorkspaceTabId,
} from "./components/WorkflowTabs";
import { FALLBACK_MOCK_VISIT } from "./mock";
import type {
  HandoffStatus,
  PhotoInfo,
  SmsDraft,
  SmsSentResult,
  VisitResult,
} from "./types";
import {
  buildVisitIndex,
  extractOfferExtras,
  formatPhotoShortLabel,
  photoUrl,
} from "./utils/visitHelpers";

const API_BASE =
  (import.meta.env.VITE_API_BASE as string | undefined)?.replace(/\/+$/, "") ||
  "/api";

const POLL_INTERVAL_MS = 1500;

async function readErrorDetail(res: Response): Promise<string> {
  try {
    const data = (await res.json()) as { detail?: string };
    if (data && typeof data.detail === "string") {
      return data.detail;
    }
  } catch {
    // Ignore JSON parse errors
  }
  return `HTTP ${res.status}`;
}

export function App() {
  const [visit, setVisit] = useState<VisitResult | null>(null);
  const [loading, setLoading] = useState(true);
  const [usingFallback, setUsingFallback] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const [activeTab, setActiveTab] = useState<WorkspaceTabId>("site-doc");
  const [siteDocSelection, setSiteDocSelection] = useState<SiteDocSelection>({
    mode: "segment",
    segmentKey: "seg-0-0",
  });
  const [highlightedItemId, setHighlightedItemId] = useState<string | null>(
    null
  );

  const [intakeOpen, setIntakeOpen] = useState(false);
  const [syncOpen, setSyncOpen] = useState(false);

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
  const [sentSms, setSentSms] = useState<SmsSentResult | null>(null);

  const [previewPhoto, setPreviewPhoto] = useState<PhotoInfo | null>(null);
  const lightboxRef = useRef<HTMLDialogElement | null>(null);
  const lightboxPressedOutsideRef = useRef(false);
  const lightboxTitleId = useId();

  const [needsLogin, setNeedsLogin] = useState(false);
  const [loginNotice, setLoginNotice] = useState<string | null>(null);

  const pollAbortRef = useRef<AbortController | null>(null);

  const apiFetch = useCallback(async (url: string, init?: RequestInit) => {
    const res = await fetch(url, init);
    if (res.status === 401) {
      setLoginNotice("Session ended, please sign in again.");
      setNeedsLogin(true);
      throw new Error("please sign in again");
    }
    return res;
  }, []);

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

  // Native modal <dialog> control for photo lightbox
  useEffect(() => {
    const dialog = lightboxRef.current;
    if (!dialog) return;
    if (previewPhoto) {
      if (!dialog.open) dialog.showModal();
    } else if (dialog.open) {
      dialog.close();
    }
  }, [previewPhoto]);

  useEffect(() => {
    const dialog = lightboxRef.current;
    if (!dialog) return;
    const handleClose = () => {
      dialog.returnValue = "";
      setPreviewPhoto(null);
    };
    dialog.addEventListener("close", handleClose);
    return () => dialog.removeEventListener("close", handleClose);
  }, []);

  const resetForVisit = useCallback((nextVisit: VisitResult) => {
    setVisit(nextVisit);
    setSmsDraft(null);
    setSentSms(null);
    setSmsError(null);
    setActiveTab("site-doc");
    setSiteDocSelection({ mode: "segment", segmentKey: "seg-0-0" });
    setHighlightedItemId(null);
  }, []);

  const loadSample = useCallback(async () => {
    stopPolling();
    setAnalyzing(false);
    setUploadStatus(null);
    setUploadError(null);
    setLoading(true);
    setErrorMsg(null);
    try {
      const res = await fetch(`${API_BASE}/visits/sample`);
      if (res.status === 401) {
        setNeedsLogin(true);
        return;
      }
      if (!res.ok) {
        throw new Error(await readErrorDetail(res));
      }
      const data = (await res.json()) as VisitResult;
      resetForVisit(data);
      setUsingFallback(false);
      setLiveNotice("Loaded sample site visit.");
    } catch (err) {
      const reason = err instanceof Error ? err.message : "network error";
      setErrorMsg(
        `Could not reach the site visit service (${reason}). Showing offline preview.`
      );
      resetForVisit(FALLBACK_MOCK_VISIT);
      setUsingFallback(true);
    } finally {
      setLoading(false);
    }
  }, [stopPolling, resetForVisit]);

  useEffect(() => {
    void loadSample();
  }, [loadSample]);

  const handleSignOut = useCallback(async () => {
    stopPolling();
    try {
      await fetch(`${API_BASE}/auth/logout`, { method: "POST" });
    } catch {
      // Clear local session view even if server is already offline
    }
    setVisit(null);
    setIntakeOpen(false);
    setSyncOpen(false);
    setPreviewPhoto(null);
    setLoginNotice("Signed out.");
    setNeedsLogin(true);
  }, [stopPolling]);

  const handleSubmitVisit = useCallback(
    async (formData: FormData) => {
      stopPolling();
      const controller = new AbortController();
      pollAbortRef.current = controller;

      setAnalyzing(true);
      setUploadError(null);
      setErrorMsg(null);
      setUploadStatus("Uploading site visit files and starting analysis…");

      try {
        const postRes = await apiFetch(`${API_BASE}/visits`, {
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
          resetForVisit(initial);
          setUsingFallback(false);
          setUploadStatus(`Visit ${initial.visitId} ready.`);
          setLiveNotice("New visit ready.");
          setAnalyzing(false);
          setIntakeOpen(false);
          return;
        }

        const visitId = initial.visitId;
        setUploadStatus(
          "Triaging site photos and extracting facts from the meeting transcript…"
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

          const pollRes = await apiFetch(
            `${API_BASE}/visits/${encodeURIComponent(visitId)}`,
            { signal: controller.signal }
          );
          if (pollRes.status === 202) continue;
          if (!pollRes.ok) {
            throw new Error(await readErrorDetail(pollRes));
          }
          const completed = (await pollRes.json()) as VisitResult;
          resetForVisit(completed);
          setUsingFallback(false);
          setUploadStatus(
            `Analysis complete (${completed.photos.length} photos, ${completed.flags.length} flags).`
          );
          setLiveNotice("New site visit analysis complete.");
          setAnalyzing(false);
          setIntakeOpen(false);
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
    [stopPolling, apiFetch, resetForVisit]
  );

  const handlePatchItem = useCallback(
    async (itemId: string, value: unknown) => {
      if (!visit || usingFallback) return;
      setSavingItems((prev) => ({ ...prev, [itemId]: true }));
      setErrorMsg(null);
      try {
        const res = await apiFetch(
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
        setSmsDraft(null);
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
    [visit, usingFallback, apiFetch]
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
        const res = await apiFetch(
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
        setSmsDraft(null);
        setLiveNotice(
          `Added ${files.length} photo(s) and updated checklist.`
        );
      } catch (err) {
        const reason = err instanceof Error ? err.message : "network error";
        setErrorMsg(`Could not add photo: ${reason}`);
      } finally {
        setAddingPhoto(false);
      }
    },
    [visit, usingFallback, apiFetch]
  );

  const handleDraftSms = useCallback(async () => {
    if (!visit || usingFallback) return;
    setDraftingSms(true);
    setSmsError(null);
    setSentSms(null);
    try {
      const res = await apiFetch(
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
      setLiveNotice("Drafted homeowner follow-up SMS.");
    } catch (err) {
      const reason = err instanceof Error ? err.message : "network error";
      setSmsError(`Could not draft homeowner SMS: ${reason}`);
    } finally {
      setDraftingSms(false);
    }
  }, [visit, usingFallback, apiFetch]);

  const handleApproveSendSms = useCallback(
    async (message: string) => {
      if (!visit || usingFallback) return;
      setSendingSms(true);
      setSmsError(null);
      try {
        const askUrl = `${API_BASE}/visits/${encodeURIComponent(visit.visitId)}/ask`;
        const approveRes = await apiFetch(askUrl, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action: "approve", message }),
        });
        if (!approveRes.ok) {
          throw new Error(await readErrorDetail(approveRes));
        }
        const { approvalId } = (await approveRes.json()) as {
          approvalId: string;
        };
        const sendRes = await apiFetch(askUrl, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action: "send", approvalId }),
        });
        if (!sendRes.ok) {
          throw new Error(await readErrorDetail(sendRes));
        }
        const sent = (await sendRes.json()) as SmsSentResult;
        setSentSms(sent);
        setLiveNotice("Approved SMS sent via Vonage.");
      } catch (err) {
        const reason = err instanceof Error ? err.message : "network error";
        setSmsError(`Could not send SMS: ${reason}`);
      } finally {
        setSendingSms(false);
      }
    },
    [visit, usingFallback, apiFetch]
  );

  // Auto-draft SMS when opening Tab 6 so the homeowner view is immediately ready to review
  useEffect(() => {
    if (
      activeTab === "homeowner" &&
      visit &&
      !usingFallback &&
      !smsDraft &&
      !sentSms &&
      !draftingSms &&
      !smsError
    ) {
      void handleDraftSms();
    }
  }, [
    activeTab,
    visit,
    usingFallback,
    smsDraft,
    sentSms,
    draftingSms,
    smsError,
    handleDraftSms,
  ]);

  const index = useMemo(
    () => (visit ? buildVisitIndex(visit) : null),
    [visit]
  );

  const offerExtras = useMemo(
    () =>
      visit && index
        ? extractOfferExtras(visit, index.handoffByTeam.get("offer"))
        : [],
    [visit, index]
  );

  const workflowTabs: WorkflowTabDef[] = useMemo(() => {
    if (!index) return [];
    const docOpenCount = index.counts.missing + index.counts.conflict;
    const docStatus: HandoffStatus =
      index.counts.conflict > 0
        ? "blocked"
        : index.counts.missing > 0
          ? "warn"
          : "ready";

    const teamTab = (
      id: WorkspaceTabId,
      step: number,
      label: string,
      team: "planning" | "offer" | "grid" | "crew" | "homeowner"
    ): WorkflowTabDef => {
      const row = index.handoffByTeam.get(team);
      const status: HandoffStatus = row?.status ?? "ready";
      const count = row?.count ?? 0;
      const badgeText =
        status === "ready"
          ? "Ready"
          : status === "blocked"
            ? `Blocked · ${count}`
            : `${count}`;
      return { id, step, label, status, count, badgeText };
    };

    return [
      {
        id: "site-doc",
        step: 1,
        label: "Site documentation",
        status: docStatus,
        count: docOpenCount,
        badgeText: docOpenCount === 0 ? "Ready" : `${docOpenCount} open`,
      },
      teamTab("planning", 2, "Planning & Existing", "planning"),
      teamTab("offer", 3, "Offer & Extras", "offer"),
      teamTab("grid", 4, "Grid registration", "grid"),
      teamTab("crew", 5, "Install crew", "crew"),
      teamTab("homeowner", 6, "Homeowner (SMS)", "homeowner"),
    ];
  }, [index]);

  const handleJumpToItem = useCallback(
    (itemId: string) => {
      if (!index) return;
      const segKey = index.itemSegmentKeyById.get(itemId);
      setActiveTab("site-doc");
      if (segKey) {
        setSiteDocSelection({ mode: "segment", segmentKey: segKey });
      }
      setHighlightedItemId(itemId);
      window.setTimeout(() => {
        setHighlightedItemId((cur) => (cur === itemId ? null : cur));
      }, 2400);
    },
    [index]
  );

  if (needsLogin) {
    return (
      <div className="login-page">
        <p className="login-brand">Site Visit Copilot · for Reonic</p>
        <LoginCard
          apiBase={API_BASE}
          notice={loginNotice}
          onSignedIn={() => {
            setNeedsLogin(false);
            setLoginNotice(null);
            void loadSample();
          }}
        />
      </div>
    );
  }

  const lightboxLabel =
    previewPhoto && index
      ? formatPhotoShortLabel(
          previewPhoto.file,
          index.photoByFile,
          index.slotTitleById
        )
      : "Site photo";

  return (
    <div className="app-frame rx-app">
      <a href="#main-content" className="skip-link visually-hidden">
        Skip to content
      </a>

      {/* Left app sidebar, laid out like Reonic's workspace navigation */}
      <aside className="rx-sidebar" aria-label="Copilot navigation">
        <div className="rx-account">
          <span className="rx-avatar" aria-hidden="true">
            SV
          </span>
          <div className="rx-account-text">
            <strong>Site Visit Copilot</strong>
            <span>for Reonic</span>
          </div>
        </div>
        <nav className="rx-nav" aria-label="Site visits">
          <p className="rx-nav-heading">Site visits</p>
          <button
            type="button"
            className={
              visit?.visitId === "sample" ? "rx-nav-item is-active" : "rx-nav-item"
            }
            onClick={() => {
              void loadSample();
            }}
          >
            Sample visit
          </button>
          {visit && visit.visitId !== "sample" && (
            <span className="rx-nav-item is-active">Latest upload</span>
          )}
          <button
            type="button"
            className="rx-nav-item"
            aria-expanded={intakeOpen}
            aria-controls="intake-drawer"
            onClick={() => setIntakeOpen(true)}
          >
            + New visit
          </button>
          <p className="rx-nav-heading">Copilot</p>
          <button
            type="button"
            className="rx-nav-item"
            disabled={!visit}
            onClick={() => setSyncOpen(true)}
          >
            Sync to Reonic
          </button>
        </nav>
        <div className="rx-sidebar-foot">
          <span className={usingFallback ? "rx-conn rx-conn-off" : "rx-conn"}>
            {usingFallback ? "Offline preview" : "Copilot API connected"}
          </span>
        </div>
      </aside>

      <div className="rx-workspace">
        {/* Breadcrumb bar like Reonic's project header */}
        <header className="app-header rx-topbar">
          <div className="rx-topbar-row">
            <nav className="rx-breadcrumb" aria-label="Breadcrumb">
              <h1 className="rx-crumb">Site Visit Copilot · for Reonic</h1>
              {visit && (
                <>
                  <span className="rx-crumb-sep" aria-hidden="true">
                    /
                  </span>
                  <span className="rx-crumb-current">
                    {visit.visitId === "sample"
                      ? "Sample visit"
                      : `Visit ${visit.visitId.slice(0, 8)}`}
                  </span>
                </>
              )}
            </nav>
            <div className="rx-topbar-actions">
              {visit && (
                <span className="rx-status-pill">
                  {usingFallback
                    ? "Offline preview"
                    : workflowTabs.some((t) => t.status === "blocked")
                      ? "Review needed"
                      : "Ready to sync"}
                </span>
              )}
              <span className="rx-user">
                <span className="rx-user-avatar" aria-hidden="true">
                  IN
                </span>
                Installer
              </span>
              <button
                type="button"
                className="rx-text-btn"
                aria-expanded={intakeOpen}
                aria-controls="intake-drawer"
                onClick={() => setIntakeOpen(true)}
              >
                New visit
              </button>
              <button
                type="button"
                className="rx-text-btn"
                onClick={() => {
                  void loadSample();
                }}
              >
                Reload sample
              </button>
              <button
                type="button"
                className="rx-text-btn"
                disabled={!visit}
                onClick={() => setSyncOpen(true)}
              >
                Sync to Reonic
              </button>
              <button
                type="button"
                className="rx-text-btn"
                onClick={() => {
                  void handleSignOut();
                }}
              >
                Sign out
              </button>
            </div>
          </div>

          {/* Single numbered workflow tab bar */}
          {workflowTabs.length > 0 && (
            <WorkflowTabs
              tabs={workflowTabs}
              activeTab={activeTab}
              onSelectTab={setActiveTab}
            />
          )}
        </header>

      <div className="app-shell">
        <main id="main-content" className="app-main" tabIndex={-1}>
          {errorMsg && (
            <div className="banner-warn" role="alert">
              <span>{errorMsg}</span>
              <button
                type="button"
                className="btn-secondary"
                onClick={() => {
                  void loadSample();
                }}
              >
                Retry
              </button>
            </div>
          )}

          {/* Centralized polite live region for notices */}
          <div className="visually-hidden" role="status" aria-live="polite">
            {liveNotice ?? ""}
          </div>

          {loading && !visit ? (
            <section
              className="skeleton-stack"
              aria-label="Loading site visit"
              aria-busy="true"
            >
              <div className="card skeleton-card">
                <div className="skeleton-line skeleton-w-40" />
                <div className="skeleton-line skeleton-w-80" />
                <div className="skeleton-line skeleton-w-60" />
              </div>
              <div className="card skeleton-card">
                <div className="skeleton-line skeleton-w-30" />
                <div className="skeleton-line skeleton-w-90" />
                <div className="skeleton-line skeleton-w-70" />
              </div>
            </section>
          ) : (
            visit &&
            index && (
              <div
                role="tabpanel"
                aria-labelledby={`workspace-tab-${activeTab}`}
                className="workspace-panel-host"
              >
                {activeTab === "site-doc" && (
                  <ChecklistView
                    visit={visit}
                    apiBase={API_BASE}
                    index={index}
                    selection={siteDocSelection}
                    highlightedItemId={highlightedItemId}
                    disabled={usingFallback}
                    savingItems={savingItems}
                    addingPhoto={addingPhoto}
                    onSelect={setSiteDocSelection}
                    onJumpToItem={handleJumpToItem}
                    onGoToPlanning={() => setActiveTab("planning")}
                    onPatchItem={handlePatchItem}
                    onAddPhotos={handleAddPhotos}
                    onPreviewPhoto={setPreviewPhoto}
                  />
                )}

                {activeTab === "planning" && (
                  <PlanningExistingTab
                    visit={visit}
                    apiBase={API_BASE}
                    index={index}
                    row={index.handoffByTeam.get("planning")}
                    onJumpToItem={handleJumpToItem}
                    onPreviewPhoto={setPreviewPhoto}
                    onPrevious={() => setActiveTab("site-doc")}
                    onNext={() => setActiveTab("offer")}
                    onNavigate={setActiveTab}
                  />
                )}

                {activeTab === "offer" && (
                  <OfferExtrasTab
                    visit={visit}
                    apiBase={API_BASE}
                    index={index}
                    row={index.handoffByTeam.get("offer")}
                    onJumpToItem={handleJumpToItem}
                    onPreviewPhoto={setPreviewPhoto}
                    onPrevious={() => setActiveTab("planning")}
                    onNext={() => setActiveTab("grid")}
                    onNavigate={setActiveTab}
                  />
                )}

                {activeTab === "grid" && (
                  <div className="rx-planning">
                    <PlanSideNav
                      visit={visit}
                      index={index}
                      active="grid"
                      onNavigate={setActiveTab}
                    />
                    <div className="rx-plan-body">
                      <SimpleTeamTab
                        eyebrow="Grid registration"
                        title="Grid operator registration readiness"
                        lead="Required grid registration documents, meter readings, and main fuse checks."
                        emptyMessage="No open blockers — Grid registration can start right away."
                        row={index.handoffByTeam.get("grid")}
                        index={index}
                        onJumpToItem={handleJumpToItem}
                      />
                    </div>
                  </div>
                )}

                {activeTab === "crew" && (
                  <div className="rx-planning">
                    <PlanSideNav
                      visit={visit}
                      index={index}
                      active="crew"
                      onNavigate={setActiveTab}
                    />
                    <div className="rx-plan-body">
                      <SimpleTeamTab
                        eyebrow="Install crew"
                        title="Site safety, access & installation hazards"
                        lead="Physical constraints flagged from site photos and walkthrough notes."
                        emptyMessage="No site hazards flagged — Install crew has clear access."
                        row={index.handoffByTeam.get("crew")}
                        index={index}
                        onJumpToItem={handleJumpToItem}
                      />
                    </div>
                  </div>
                )}

                {activeTab === "homeowner" && (
                  <div className="rx-planning">
                    <PlanSideNav
                      visit={visit}
                      index={index}
                      active="homeowner"
                      onNavigate={setActiveTab}
                    />
                    <div className="rx-plan-body">
                      <HomeownerSmsTab
                        row={index.handoffByTeam.get("homeowner")}
                        index={index}
                        disabled={usingFallback}
                        draft={smsDraft}
                        drafting={draftingSms}
                        sending={sendingSms}
                        sentResult={sentSms}
                        sendError={smsError}
                        onDraftSms={handleDraftSms}
                        onApproveSend={handleApproveSendSms}
                        onJumpToItem={handleJumpToItem}
                      />
                    </div>
                  </div>
                )}
              </div>
            )
          )}
        </main>
      </div>
      </div>

      {/* Intake drawer (unified dropzone) */}
      <IntakeDrawer
        open={intakeOpen}
        onClose={() => {
          if (!analyzing) setIntakeOpen(false);
        }}
        onSubmitVisit={handleSubmitVisit}
        analyzing={analyzing}
        elapsedSeconds={elapsedSeconds}
        statusMessage={uploadStatus}
        errorMessage={uploadError}
      />

      {/* Demo Sync to Reonic dialog */}
      {visit && index && (
        <SyncDialog
          open={syncOpen}
          visit={visit}
          index={index}
          offerExtras={offerExtras}
          onClose={() => setSyncOpen(false)}
          onSynced={() =>
            setLiveNotice("Demo sync preview confirmed; no network call sent.")
          }
        />
      )}

      {/* Photo lightbox modal */}
      <dialog
        ref={lightboxRef}
        className="photo-dialog"
        aria-labelledby={lightboxTitleId}
        onPointerDown={(event) => {
          const dlg = lightboxRef.current;
          if (!dlg) return;
          const rect = dlg.getBoundingClientRect();
          lightboxPressedOutsideRef.current =
            event.clientX < rect.left ||
            event.clientX > rect.right ||
            event.clientY < rect.top ||
            event.clientY > rect.bottom;
        }}
        onPointerUp={(event) => {
          const dlg = lightboxRef.current;
          if (!dlg) return;
          const rect = dlg.getBoundingClientRect();
          const outside =
            event.clientX < rect.left ||
            event.clientX > rect.right ||
            event.clientY < rect.top ||
            event.clientY > rect.bottom;
          if (lightboxPressedOutsideRef.current && outside) {
            setPreviewPhoto(null);
          }
          lightboxPressedOutsideRef.current = false;
        }}
      >
        {previewPhoto && visit && (
          <div className="dialog-inner">
            <div className="dialog-head">
              <h1 id={lightboxTitleId} className="dialog-title">
                {lightboxLabel}
              </h1>
              <button
                type="button"
                className="btn-secondary"
                autoFocus
                onClick={() => setPreviewPhoto(null)}
              >
                Close
              </button>
            </div>
            <img
              src={photoUrl(API_BASE, visit.visitId, previewPhoto.file)}
              alt={lightboxLabel}
              className="dialog-img"
            />
            <p className="dialog-meta">
              <span className={`quality-tag quality-${previewPhoto.quality}`}>
                quality: {previewPhoto.quality}
              </span>
              <span>{previewPhoto.shows}</span>
            </p>
          </div>
        )}
      </dialog>
    </div>
  );
}

export default App;
