import type {
  ChecklistItem,
  Evidence,
  Flag,
  HandoffRow,
  HandoffStatus,
  HandoffTeam,
  ItemStatus,
  PhotoInfo,
  VisitResult,
} from "../types";

export const STATUS_LABELS: Record<ItemStatus, string> = {
  filled: "Filled",
  conflict: "Conflict",
  needs_human: "Needs review",
  missing: "Missing",
};

export function formatTime(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds));
  const mins = Math.floor(total / 60);
  const secs = total % 60;
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

export function photoUrl(apiBase: string, visitId: string, file: string): string {
  return `${apiBase}/visits/${encodeURIComponent(visitId)}/photos/${encodeURIComponent(file)}`;
}

export function cleanShortTitle(raw: string): string {
  const noParens = raw.replace(/\s*\([^)]*\)/g, "");
  return noParens.replace(/\s+/g, " ").trim().replace(/[?:.]+$/, "");
}

function shortenPhrase(cleaned: string): string {
  if (cleaned.length <= 28) return cleaned;
  const beforeClause = cleaned
    .split(/\s*(?:,|;|\bon\b|\bshowing\b|\bwith\b)\s*/i)[0]
    ?.trim();
  if (beforeClause && beforeClause.length >= 6 && beforeClause.length <= 28) {
    return beforeClause;
  }
  const words = cleaned.split(/\s+/);
  let out = "";
  for (const w of words) {
    const candidate = out ? `${out} ${w}` : w;
    if (candidate.length > 28 && out) break;
    out = candidate;
  }
  return out || cleaned.slice(0, 28).trimEnd();
}

export function formatPhotoShortLabel(
  file: string,
  photoByFile: Map<string, PhotoInfo>,
  slotTitleById: Map<string, string>
): string {
  const info = photoByFile.get(file);
  if (info && info.slots.length > 0) {
    for (const sid of info.slots) {
      const slotTitle = slotTitleById.get(sid);
      if (slotTitle) {
        const cleaned = cleanShortTitle(slotTitle);
        if (cleaned) {
          const concise = shortenPhrase(cleaned);
          return /photo|foto/i.test(concise) ? concise : `${concise} photo`;
        }
      }
    }
  }
  if (info?.shows) {
    const firstClause = cleanShortTitle(info.shows.split(/[.;,:]/)[0] ?? "");
    if (firstClause) {
      const words = firstClause.split(/\s+/).slice(0, 4).join(" ");
      return /photo|foto/i.test(words) ? words : `${words} photo`;
    }
  }
  return "Site photo";
}

export function isFillable(
  item: ChecklistItem
): item is Extract<
  ChecklistItem,
  { type: "Radio" | "Checkbox" | "Freetext" | "Image" }
> {
  return (
    item.type === "Radio" ||
    item.type === "Checkbox" ||
    item.type === "Freetext" ||
    item.type === "Image"
  );
}

export function isItemRequired(item: ChecklistItem): boolean {
  if ("required" in item && Boolean(item.required)) return true;
  if (item.type === "Image" && "parts" in item && Array.isArray(item.parts)) {
    return item.parts.some((p) => Boolean(p.required));
  }
  if (item.type === "Checkbox" && "parts" in item && Array.isArray(item.parts)) {
    return item.parts.some((p) => Boolean(p.required));
  }
  return false;
}

export function countMissingRequiredInItem(item: ChecklistItem): number {
  if (!isFillable(item)) return 0;
  const res = item.result;
  if (item.type === "Image" && "parts" in item && Array.isArray(item.parts)) {
    const slotMap =
      res?.value && !Array.isArray(res.value) && typeof res.value === "object"
        ? (res.value as Record<string, string[]>)
        : {};
    return item.parts.filter(
      (p) => Boolean(p.required) && (slotMap[p.id]?.length ?? 0) === 0
    ).length;
  }
  if (!isItemRequired(item)) return 0;
  return (res?.status ?? "missing") === "missing" ? 1 : 0;
}

export function formatItemAnswer(item: ChecklistItem): string | null {
  if (!isFillable(item)) return null;
  const res = item.result;
  if (!res || res.value === null || res.value === undefined) return null;

  if (item.type === "Radio" && "parts" in item && Array.isArray(item.parts)) {
    const part = item.parts.find((p) => p.id === res.value);
    return part ? part.text : String(res.value);
  }
  if (item.type === "Checkbox" && "parts" in item && Array.isArray(item.parts)) {
    const ids = Array.isArray(res.value) ? res.value : [];
    if (ids.length === 0) return null;
    return ids
      .map((id) => item.parts.find((p) => p.id === id)?.text ?? id)
      .join(", ");
  }
  if (item.type === "Freetext") {
    const txt = typeof res.value === "string" ? res.value.trim() : "";
    return txt || null;
  }
  if (item.type === "Image" && "parts" in item && Array.isArray(item.parts)) {
    const slotMap =
      !Array.isArray(res.value) && typeof res.value === "object"
        ? (res.value as Record<string, string[]>)
        : {};
    const total = Object.values(slotMap).reduce((sum, arr) => sum + arr.length, 0);
    return total > 0 ? `${total} photo${total === 1 ? "" : "s"} attached` : null;
  }
  return null;
}

export type SegmentEntry = {
  key: string;
  bIdx: number;
  sIdx: number;
  code: string;
  blockName: string;
  blockColor: string;
  segName: string;
  segColor: string;
  items: ChecklistItem[];
  totalFillable: number;
  filledCount: number;
  missingCount: number;
  missingRequiredCount: number;
  conflictCount: number;
  needsHumanCount: number;
  ringState: "complete" | "attention" | "empty";
  flags: Flag[];
};

export type BlockGroup = {
  bIdx: number;
  name: string;
  color: string;
  segments: SegmentEntry[];
};

export type VisitIndex = {
  photoByFile: Map<string, PhotoInfo>;
  slotTitleById: Map<string, string>;
  itemTitleById: Map<string, string>;
  itemById: Map<string, ChecklistItem>;
  itemSegmentKeyById: Map<string, string>;
  segments: SegmentEntry[];
  segmentByKey: Map<string, SegmentEntry>;
  blocks: BlockGroup[];
  counts: Record<ItemStatus, number>;
  totalFillable: number;
  missingRequiredTotal: number;
  unassignedFlags: Flag[];
  handoffByTeam: Map<HandoffTeam, HandoffRow>;
};

export function buildVisitIndex(visit: VisitResult): VisitIndex {
  const photoByFile = new Map<string, PhotoInfo>();
  for (const p of visit.photos) {
    photoByFile.set(p.file, p);
  }

  const slotTitleById = new Map<string, string>();
  const itemTitleById = new Map<string, string>();
  const itemById = new Map<string, ChecklistItem>();
  const itemSegmentKeyById = new Map<string, string>();
  const segments: SegmentEntry[] = [];
  const segmentByKey = new Map<string, SegmentEntry>();
  const blocks: BlockGroup[] = [];

  const counts: Record<ItemStatus, number> = {
    filled: 0,
    missing: 0,
    conflict: 0,
    needs_human: 0,
  };
  let missingRequiredTotal = 0;

  visit.checklist.blocks.forEach((block, bIdx) => {
    const blockColor = block.backgroundColor || "#2563eb";
    const blockSegments: SegmentEntry[] = [];

    block.segments.forEach((seg, sIdx) => {
      const key = `seg-${bIdx}-${sIdx}`;
      const code = `${bIdx + 1}.${sIdx + 1}`;
      const segColor = seg.backgroundColor || blockColor;

      let totalFillable = 0;
      let filledCount = 0;
      let missingCount = 0;
      let missingRequiredCount = 0;
      let conflictCount = 0;
      let needsHumanCount = 0;

      for (const item of seg.items) {
        itemById.set(item.id, item);
        itemSegmentKeyById.set(item.id, key);
        if ("title" in item && item.title) {
          itemTitleById.set(item.id, item.title);
        }
        if (item.type === "Image" && "parts" in item && Array.isArray(item.parts)) {
          for (const part of item.parts) {
            if (part.id && part.title) {
              slotTitleById.set(part.id, part.title);
            }
          }
        }
        if (isFillable(item)) {
          totalFillable += 1;
          const st: ItemStatus = item.result?.status ?? "missing";
          counts[st] += 1;
          if (st === "filled") filledCount += 1;
          else if (st === "missing") missingCount += 1;
          else if (st === "conflict") conflictCount += 1;
          else if (st === "needs_human") needsHumanCount += 1;

          const reqMiss = countMissingRequiredInItem(item);
          missingRequiredCount += reqMiss;
          missingRequiredTotal += reqMiss;
        }
      }

      const ringState: "complete" | "attention" | "empty" =
        totalFillable > 0 &&
        filledCount === totalFillable &&
        conflictCount === 0 &&
        needsHumanCount === 0
          ? "complete"
          : filledCount > 0 || conflictCount > 0 || needsHumanCount > 0
            ? "attention"
            : "empty";

      const entry: SegmentEntry = {
        key,
        bIdx,
        sIdx,
        code,
        blockName: block.name,
        blockColor,
        segName: seg.name,
        segColor,
        items: seg.items,
        totalFillable,
        filledCount,
        missingCount,
        missingRequiredCount,
        conflictCount,
        needsHumanCount,
        ringState,
        flags: [],
      };
      segments.push(entry);
      segmentByKey.set(key, entry);
      blockSegments.push(entry);
    });

    blocks.push({
      bIdx,
      name: block.name,
      color: blockColor,
      segments: blockSegments,
    });
  });

  // Assign risk/conflict flags into the segment(s) they belong to; keep summary missing flags out of segment banners
  const unassignedFlags: Flag[] = [];
  for (const fl of visit.flags) {
    if (fl.level === "missing") continue;
    const matchedKeys = new Set<string>();
    for (const iid of fl.itemIds) {
      const skey = itemSegmentKeyById.get(iid);
      if (skey) matchedKeys.add(skey);
    }
    if (matchedKeys.size === 0) {
      unassignedFlags.push(fl);
    } else {
      for (const skey of matchedKeys) {
        segmentByKey.get(skey)?.flags.push(fl);
      }
    }
  }

  const totalFillable =
    counts.filled + counts.missing + counts.conflict + counts.needs_human;

  const handoffByTeam = new Map<HandoffTeam, HandoffRow>();
  for (const row of visit.handoff ?? []) {
    handoffByTeam.set(row.team, row);
  }

  return {
    photoByFile,
    slotTitleById,
    itemTitleById,
    itemById,
    itemSegmentKeyById,
    segments,
    segmentByKey,
    blocks,
    counts,
    totalFillable,
    missingRequiredTotal,
    unassignedFlags,
    handoffByTeam,
  };
}

export type ExistingTechRow = {
  key: string;
  category: string;
  label: string;
  answer: string;
  status: ItemStatus;
  evidence: Evidence[];
  itemId: string;
  segmentCode: string;
};

const EXISTING_TECH_MATCHERS: Array<{
  key: string;
  category: string;
  pattern: RegExp;
}> = [
  {
    key: "existing_pv",
    category: "Existing PV",
    pattern: /existing\s+pv|current\s+solar\s+generation|bestehende\s+pv|balcony\s+solar/i,
  },
  {
    key: "solar_thermal",
    category: "Solar thermal",
    pattern: /solar\s+thermal|solarthermie/i,
  },
  {
    key: "heating",
    category: "Current heating",
    pattern: /current\s+heating|existing\s+boiler|heating\s+system|heizung/i,
  },
  {
    key: "hot_water",
    category: "Hot water",
    pattern: /hot\s+water|warmwasser/i,
  },
  {
    key: "roof",
    category: "Roof & tiles",
    pattern: /tile\s+type|roof\s+covering|roof\s+pitch|roof\s+inclination|dachziegel/i,
  },
  {
    key: "heritage",
    category: "Heritage status",
    pattern: /listed|heritage|monument|denkmal/i,
  },
  {
    key: "meter_cabinet",
    category: "Meter cabinet",
    pattern: /meter\s+cabinet\s+replacement|distribution\s+panel\s+need\s+upgrad/i,
  },
];

export function extractExistingTechRows(index: VisitIndex): ExistingTechRow[] {
  const rows: ExistingTechRow[] = [];
  const seenItemIds = new Set<string>();

  for (const matcher of EXISTING_TECH_MATCHERS) {
    for (const seg of index.segments) {
      for (const item of seg.items) {
        if (seenItemIds.has(item.id) || !isFillable(item) || item.type === "Image") {
          continue;
        }
        const title = "title" in item && item.title ? item.title : "";
        if (!matcher.pattern.test(title)) continue;

        seenItemIds.add(item.id);
        const answer = formatItemAnswer(item);
        const status: ItemStatus = item.result?.status ?? "missing";
        rows.push({
          key: `${matcher.key}-${item.id}`,
          category: matcher.category,
          label: cleanShortTitle(title),
          answer: answer ?? "Not answered yet",
          status,
          evidence: item.result?.evidence ?? [],
          itemId: item.id,
          segmentCode: seg.code,
        });
      }
    }
  }
  return rows;
}

export type OfferExtraCard = {
  label: string;
  reason: string;
  status: HandoffStatus;
  itemIds: string[];
  evidence: Evidence[];
  source?: string;
};

export function extractOfferExtras(
  visit: VisitResult,
  offerRow: HandoffRow | undefined
): OfferExtraCard[] {
  const entries = offerRow?.items ?? [];
  return entries.map((entry) => {
    const evidence: Evidence[] = [];
    let source: string | undefined;

    for (const fl of visit.flags) {
      if (fl.level !== "risk") continue;
      const sharesItem = entry.itemIds.some((id) => fl.itemIds.includes(id));
      const labelWords = entry.label.toLowerCase().split(/\W+/).filter((w) => w.length >= 4);
      const matchesText = labelWords.some((w) => fl.text.toLowerCase().includes(w));
      if (sharesItem || matchesText) {
        if (!source && fl.source) source = fl.source;
        for (const ev of fl.evidence ?? []) {
          const dup = evidence.some((existing) =>
            existing.kind === "photo" && ev.kind === "photo"
              ? existing.file === ev.file
              : existing.kind === "transcript" && ev.kind === "transcript"
                ? existing.segment === ev.segment && existing.quote === ev.quote
                : false
          );
          if (!dup) evidence.push(ev);
        }
      }
    }

    return {
      label: entry.label,
      reason: entry.reason,
      status: entry.status,
      itemIds: entry.itemIds,
      evidence: evidence.slice(0, 4),
      source,
    };
  });
}
