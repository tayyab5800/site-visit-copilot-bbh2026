import { Fragment, useEffect, useId, useRef, type KeyboardEvent } from "react";
import type { HandoffStatus } from "../types";

export type WorkspaceTabId =
  | "site-doc"
  | "planning"
  | "offer"
  | "grid"
  | "crew"
  | "homeowner";

export type WorkflowTabDef = {
  id: WorkspaceTabId;
  step: number;
  label: string;
  status: HandoffStatus;
  count: number;
  badgeText: string;
};

type Props = {
  tabs: WorkflowTabDef[];
  activeTab: WorkspaceTabId;
  onSelectTab: (tabId: WorkspaceTabId) => void;
};

export function WorkflowTabs({ tabs, activeTab, onSelectTab }: Props) {
  const navId = useId();
  const tabRefs = useRef<Record<string, HTMLButtonElement | null>>({});

  useEffect(() => {
    const btn = tabRefs.current[activeTab];
    btn?.scrollIntoView({
      block: "nearest",
      inline: "nearest",
      ...({ container: "nearest" } as Record<string, string>),
    });
  }, [activeTab]);

  function select(id: WorkspaceTabId, focusTab = false) {
    onSelectTab(id);
    const btn = tabRefs.current[id];
    if (btn) {
      if (focusTab) btn.focus();
      btn.scrollIntoView({
        block: "nearest",
        inline: "nearest",
        ...({ container: "nearest" } as Record<string, string>),
      });
    }
  }

  function handleKeyDown(event: KeyboardEvent<HTMLButtonElement>, idx: number) {
    const count = tabs.length;
    if (count === 0) return;

    let nextIdx: number | null = null;
    if (event.key === "ArrowRight") nextIdx = (idx + 1) % count;
    else if (event.key === "ArrowLeft") nextIdx = (idx - 1 + count) % count;
    else if (event.key === "Home") nextIdx = 0;
    else if (event.key === "End") nextIdx = count - 1;

    if (nextIdx !== null) {
      event.preventDefault();
      select(tabs[nextIdx].id, true);
    }
  }

  return (
    <div className="workflow-bar-wrap">
      <div className="workflow-bar-inner">
        <div
          id={navId}
          role="tablist"
          aria-label="Site visit workflow stages"
          className="workflow-tablist"
          {...({ focusgroup: "tablist nomemory" } as Record<string, string>)}
        >
          {tabs.map((tab, idx) => {
            const isSelected = tab.id === activeTab;
            return (
              <Fragment key={tab.id}>
              {(idx === 1 || idx === 3) && (
                <span className="workflow-chevron" aria-hidden="true">
                  ›
                </span>
              )}
              <button
                ref={(el) => {
                  tabRefs.current[tab.id] = el;
                }}
                type="button"
                role="tab"
                id={`workspace-tab-${tab.id}`}
                className="workflow-tab"
                aria-selected={isSelected}
                tabIndex={isSelected ? 0 : -1}
                {...(isSelected
                  ? ({ focusgroupstart: "" } as Record<string, string>)
                  : {})}
                onClick={() => select(tab.id)}
                onKeyDown={(e) => handleKeyDown(e, idx)}
              >
                <span className="workflow-step-num" aria-hidden="true">
                  {tab.step}
                </span>
                <span className="workflow-tab-label">{tab.label}</span>
                <span
                  className={`handoff-pill handoff-pill-${tab.status}`}
                  title={tab.badgeText}
                >
                  <span className="visually-hidden">{tab.badgeText}</span>
                  <span aria-hidden="true">{tab.count}</span>
                </span>
              </button>
              </Fragment>
            );
          })}
        </div>
      </div>
    </div>
  );
}
