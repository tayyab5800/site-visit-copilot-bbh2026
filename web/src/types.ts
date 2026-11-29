export type ItemStatus = "filled" | "missing" | "conflict" | "needs_human";

export type PhotoQuality = "ok" | "blurry" | "glare" | "finger" | "dark";

export type FlagLevel = "risk" | "missing" | "conflict";

export type Evidence =
  | { kind: "photo"; file: string }
  | { kind: "transcript"; segment: number; time: number; quote: string };

export type ItemResult = {
  value: string | string[] | Record<string, string[]> | null;
  status: ItemStatus;
  confidence: number;
  evidence: Evidence[];
  note?: string;
};

export type PhotoInfo = {
  file: string;
  shows: string;
  quality: PhotoQuality;
  slots: string[];
};

export type Flag = {
  level: FlagLevel;
  text: string;
  itemIds: string[];
  evidence?: Evidence[];
  source?: string;
};

export type ChoicePart = {
  id: string;
  text: string;
  required?: boolean;
};

export type ImagePart = {
  id: string;
  title: string;
  description?: string;
  required?: boolean;
  maxAttachments?: number;
  allowedAttachmentType?: string;
};

export type ChecklistItem =
  | { id: string; type: "Title"; title: string }
  | { id: string; type: "Description"; title: string; description: string }
  | {
      id: string;
      type: "Signature";
      title: string;
      description?: string;
      required?: boolean;
      signingPersonType?: string;
    }
  | {
      id: string;
      type: "Radio";
      title: string;
      description?: string;
      required?: boolean;
      isDropdown?: boolean;
      parts: ChoicePart[];
      result?: ItemResult;
    }
  | {
      id: string;
      type: "Checkbox";
      title: string;
      description?: string;
      parts: ChoicePart[];
      result?: ItemResult;
    }
  | {
      id: string;
      type: "Freetext";
      title: string;
      description?: string;
      required?: boolean;
      rows?: number;
      isSingleLine?: boolean;
      result?: ItemResult;
    }
  | {
      id: string;
      type: "Image";
      title: string;
      description?: string;
      parts: ImagePart[];
      result?: ItemResult;
    }
  | {
      id: string;
      type: string;
      title?: string;
      description?: string;
      result?: ItemResult;
    };

export type ChecklistSegment = {
  name: string;
  textColor?: string;
  backgroundColor?: string;
  items: ChecklistItem[];
};

export type ChecklistBlock = {
  name: string;
  textColor?: string;
  backgroundColor?: string;
  segments: ChecklistSegment[];
};

export type Checklist = {
  name?: string;
  type: string;
  blocks: ChecklistBlock[];
};

export type HandoffStatus = "ready" | "blocked" | "warn";

export type HandoffTeam = "planning" | "offer" | "grid" | "crew" | "homeowner";

export type HandoffEntry = {
  label: string;
  reason: string;
  status: HandoffStatus;
  itemIds: string[];
};

export type HandoffRow = {
  team: HandoffTeam;
  label: string;
  step: number;
  status: HandoffStatus;
  count: number;
  summary: string;
  itemIds: string[];
  notes: string[];
  items: HandoffEntry[];
};

export type VisitResult = {
  visitId: string;
  checklist: Checklist;
  photos: PhotoInfo[];
  flags: Flag[];
  handoff?: HandoffRow[];
};

export type SmsDraft = {
  visitId: string;
  status: "draft";
  message: string;
  charCount: number;
  maxRecommendedChars: number;
  missingItems: string[];
  includedItems: string[];
  from: string;
  configured: boolean;
};

export type SmsSentResult = {
  visitId: string;
  status: "sent";
  provider: string;
  messageId: string;
  from: string;
  message: string;
  charCount: number;
  messageCount: number;
};
