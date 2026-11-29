import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import type { HandoffRow, HandoffStatus } from "../types";

type Props = {
  handoff: HandoffRow[];
  itemTitleById: Map<string, string>;
  disabled?: boolean;
  onJumpToItem: (itemId: string) => void;
  onAskHomeowner: () => Promise<void>;
};

const STATUS_LABEL: Record<HandoffStatus, string> = {
  ready: "Ready",
  warn: "Warning",
  blocked: "Blocked",
};

export function HandoffPanel({
  handoff,
  itemTitleById,
  disabled = false,
  onJumpToItem,
  onAskHomeowner,
}: Props) {
  const headingId = useId();
  const baseId = useId();
  const [selectedTeam, setSelectedTeam] = useState<string>(
    () => handoff[0]?.team ?? "planning"
  );

  const tabRefs = useRef<Record<string, HTMLButtonElement | null>>({});
  const panelRefs = useRef<Record<string, HTMLDivElement | null>>({});

  const activeRow =
    handoff.find((row) => row.team === selectedTeam) ?? handoff[0] ?? null;

  // Apply hidden="until-found" progressively and sync selection on browser Find-in-page beforematch
  useEffect(() => {
    const cleanups: Array<() => void> = [];
    for (const row of handoff) {
      const panel = panelRefs.current[row.team];
      if (!panel) continue;
      const isSelected = activeRow?.team === row.team;
      if (isSelected) {
        panel.removeAttribute("hidden");
      } else {
        panel.setAttribute("hidden", "until-found");
      }
      const onBeforeMatch = () => {
        setSelectedTeam(row.team);
      };
      panel.addEventListener("beforematch", onBeforeMatch);
      cleanups.push(() =>
        panel.removeEventListener("beforematch", onBeforeMatch)
      );
    }
    return () => {
      for (const fn of cleanups) fn();
    };
  }, [handoff, activeRow?.team]);

  if (!activeRow || handoff.length === 0) {
    return null;
  }

  function selectTeam(teamKey: string, focusTab = false) {
    setSelectedTeam(teamKey);
    const btn = tabRefs.current[teamKey];
    if (btn) {
      if (focusTab) {
        btn.focus();
      }
      btn.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  }

  function handleTabKeyDown(event: KeyboardEvent<HTMLButtonElement>, idx: number) {
    const count = handoff.length;
    if (count === 0) return;

    let nextIdx: number | null = null;
    if (event.key === "ArrowRight") {
      nextIdx = (idx + 1) % count;
    } else if (event.key === "ArrowLeft") {
      nextIdx = (idx - 1 + count) % count;
    } else if (event.key === "Home") {
      nextIdx = 0;
    } else if (event.key === "End") {
      nextIdx = count - 1;
    }

    if (nextIdx !== null) {
      event.preventDefault();
      selectTeam(handoff[nextIdx].team, true);
    }
  }

  const readyCount = handoff.filter((r) => r.status === "ready").length;

  return (
    <section className="card handoff-card" aria-labelledby={headingId}>
      <div className="section-head handoff-head">
        <div>
          <h2 id={headingId}>Who can start now</h2>
          <p className="handoff-subtitle">
            {readyCount} of {handoff.length} teams ready · select a team to
            inspect open items
          </p>
        </div>
      </div>

      {/* Single-row Reonic-style numbered workflow tab bar (modern-web-guidance: tabs) */}
      <div
        role="tablist"
        aria-labelledby={headingId}
        className="handoff-tablist"
        {...({ focusgroup: "tablist nomemory" } as Record<string, string>)}
      >
        {handoff.map((row, idx) => {
          const isSelected = row.team === activeRow.team;
          const tabId = `${baseId}-tab-${row.team}`;
          return (
            <button
              key={row.team}
              ref={(el) => {
                tabRefs.current[row.team] = el;
              }}
              type="button"
              role="tab"
              id={tabId}
              className="handoff-tab"
              aria-selected={isSelected}
              tabIndex={isSelected ? 0 : -1}
              {...(isSelected
                ? ({ focusgroupstart: "" } as Record<string, string>)
                : {})}
              onClick={() => selectTeam(row.team)}
              onKeyDown={(e) => handleTabKeyDown(e, idx)}
            >
              <span className="handoff-step-num" aria-hidden="true">
                {row.step}
              </span>
              <span className="handoff-team-name">{row.label}</span>
              <span className={`handoff-pill handoff-pill-${row.status}`}>
                {row.status === "ready"
                  ? "Ready"
                  : `${STATUS_LABEL[row.status]} · ${row.count}`}
              </span>
            </button>
          );
        })}
      </div>

      {/* Panels share one grid cell with zero styling on the panel element itself (hidden="until-found" safe) */}
      <div className="handoff-panels">
        {handoff.map((row) => {
          const isSelected = row.team === activeRow.team;
          const tabId = `${baseId}-tab-${row.team}`;
          const entries = row.items ?? [];
          const hasFocusables =
            entries.some((e) => e.itemIds.length > 0) ||
            (row.team === "homeowner" && !disabled && row.count > 0);
          return (
            <div
              key={row.team}
              ref={(el) => {
                panelRefs.current[row.team] = el;
              }}
              role="tabpanel"
              aria-labelledby={tabId}
              className="handoff-tabpanel"
              hidden={!isSelected}
              tabIndex={isSelected && !hasFocusables ? 0 : undefined}
            >
              <div className="handoff-panel-body">
                <div className="handoff-panel-meta">
                  <div className="handoff-panel-title-wrap">
                    <span className={`handoff-pill handoff-pill-${row.status}`}>
                      {STATUS_LABEL[row.status]}
                    </span>
                    <strong className="handoff-panel-team">{row.label}</strong>
                    <span className="handoff-panel-summary">{row.summary}</span>
                  </div>
                  {row.team === "homeowner" && !disabled && row.count > 0 && (
                    <button
                      type="button"
                      className="btn-secondary"
                      onClick={() => {
                        void onAskHomeowner();
                      }}
                    >
                      Draft SMS
                    </button>
                  )}
                </div>

                {entries.length === 0 ? (
                  <p className="handoff-ready-msg">
                    No open blockers or warnings — {row.label} can start right
                    away.
                  </p>
                ) : (
                  <ul className="handoff-item-list">
                    {entries.map((entry, eIdx) => (
                      <li
                        key={`${row.team}-${entry.label}-${eIdx}`}
                        className={`handoff-item-row handoff-item-${entry.status}`}
                      >
                        <span
                          className={`handoff-pill handoff-pill-${entry.status}`}
                        >
                          {STATUS_LABEL[entry.status]}
                        </span>
                        <div className="handoff-item-copy">
                          <span className="handoff-item-label">
                            {entry.label}
                          </span>
                          <span className="handoff-item-reason">
                            {entry.reason}
                          </span>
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
                                {itemTitleById.get(iid) ?? "Jump to item"}
                              </button>
                            ))}
                          </div>
                        )}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            </div>
          );
        })}
      </div>
    </section>
  );
}
