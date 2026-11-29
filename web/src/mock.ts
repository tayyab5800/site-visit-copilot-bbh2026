import type { VisitResult } from "./types";

/**
 * Purely synthetic fallback fixture used only when the local FastAPI backend
 * (http://localhost:8000/visits/sample) is offline. Contains zero sponsor data.
 */
export const FALLBACK_MOCK_VISIT: VisitResult = {
  visitId: "mock-fallback-001",
  photos: [],
  flags: [
    {
      level: "risk",
      text: "Sample electrical panel risk flag (offline fallback preview).",
      itemIds: ["mock-item-panel"],
      evidence: [
        {
          kind: "transcript",
          segment: 18,
          time: 145,
          quote: "The old distribution board needs to be replaced.",
        },
      ],
    },
    {
      level: "conflict",
      text: "Sample timeline conflict between early and late statements.",
      itemIds: ["mock-item-timeline"],
      evidence: [
        {
          kind: "transcript",
          segment: 4,
          time: 32,
          quote: "We would like to start right away.",
        },
        {
          kind: "transcript",
          segment: 42,
          time: 410,
          quote: "Actually next spring makes more sense.",
        },
      ],
    },
    {
      level: "missing",
      text: "Sample missing site photo slot.",
      itemIds: ["mock-item-photo"],
    },
  ],
  handoff: [
    {
      team: "planning",
      label: "Planning",
      step: 1,
      status: "blocked",
      count: 1,
      summary: "1 blocker",
      itemIds: ["mock-item-photo"],
      notes: ["Main equipment view photo: Missing required planning photo"],
      items: [
        {
          label: "Main equipment view photo",
          reason: "Missing required planning photo",
          status: "blocked",
          itemIds: ["mock-item-photo"],
        },
      ],
    },
    {
      team: "offer",
      label: "Offer",
      step: 2,
      status: "warn",
      count: 1,
      summary: "1 cost/scope item to include",
      itemIds: ["mock-item-panel"],
      notes: ["Electrical panel upgrade: Extra cost flagged in offline fallback preview"],
      items: [
        {
          label: "Electrical panel upgrade",
          reason: "Extra cost flagged in offline fallback preview",
          status: "warn",
          itemIds: ["mock-item-panel"],
        },
      ],
    },
    {
      team: "grid",
      label: "Grid registration",
      step: 3,
      status: "ready",
      count: 0,
      summary: "Ready to start",
      itemIds: [],
      notes: [],
      items: [],
    },
    {
      team: "crew",
      label: "Install crew",
      step: 4,
      status: "ready",
      count: 0,
      summary: "Ready to start",
      itemIds: [],
      notes: [],
      items: [],
    },
    {
      team: "homeowner",
      label: "Homeowner",
      step: 5,
      status: "blocked",
      count: 1,
      summary: "1 item to request",
      itemIds: ["mock-item-photo"],
      notes: ["Main equipment view photo: Missing required photo"],
      items: [
        {
          label: "Main equipment view photo",
          reason: "Missing required photo",
          status: "blocked",
          itemIds: ["mock-item-photo"],
        },
      ],
    },
  ],
  checklist: {
    name: "Offline Fallback Checklist",
    type: "mockOffer",
    blocks: [
      {
        name: "Mock Section A",
        backgroundColor: "#2e7d32",
        textColor: "#ffffff",
        segments: [
          {
            name: "Overview & Timing",
            items: [
              { id: "mock-title-1", type: "Title", title: "Project basics" },
              {
                id: "mock-item-timeline",
                type: "Radio",
                title: "Target installation window",
                required: true,
                parts: [
                  { id: "mock-opt-now", text: "Immediate" },
                  { id: "mock-opt-later", text: "3-6 months" },
                ],
                result: {
                  value: "mock-opt-later",
                  status: "conflict",
                  confidence: 0.6,
                  evidence: [
                    {
                      kind: "transcript",
                      segment: 4,
                      time: 32,
                      quote: "We would like to start right away.",
                    },
                    {
                      kind: "transcript",
                      segment: 42,
                      time: 410,
                      quote: "Actually next spring makes more sense.",
                    },
                  ],
                  note: "Customer shifted schedule during the conversation.",
                },
              },
              {
                id: "mock-item-panel",
                type: "Radio",
                title: "Electrical panel upgrade required?",
                required: true,
                parts: [
                  { id: "mock-panel-yes", text: "Yes" },
                  { id: "mock-panel-no", text: "No" },
                ],
                result: {
                  value: "mock-panel-yes",
                  status: "filled",
                  confidence: 0.92,
                  evidence: [
                    {
                      kind: "transcript",
                      segment: 18,
                      time: 145,
                      quote: "The old distribution board needs to be replaced.",
                    },
                  ],
                },
              },
              {
                id: "mock-item-notes",
                type: "Freetext",
                title: "Additional site notes",
                required: false,
                result: {
                  value: "Start FastAPI on http://localhost:8000 to view the real sample visit.",
                  status: "filled",
                  confidence: 1.0,
                  evidence: [],
                },
              },
              {
                id: "mock-item-photo",
                type: "Image",
                title: "Site inspection photos",
                parts: [
                  {
                    id: "mock-slot-1",
                    title: "Main equipment view",
                    required: true,
                  },
                ],
                result: {
                  value: { "mock-slot-1": [] },
                  status: "missing",
                  confidence: 0.0,
                  evidence: [],
                  note: "No photos attached in offline fallback mode.",
                },
              },
              {
                id: "mock-sig-1",
                type: "Signature",
                title: "Technician sign-off",
                required: true,
              },
            ],
          },
        ],
      },
    ],
  },
};
