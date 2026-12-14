// Welcome-screen content. Pure (unit-tested).

export type QuickStartIcon = "compare" | "policy" | "chart" | "file";

export interface QuickStart {
  icon: QuickStartIcon;
  title: string;
  prompt: string;
  /** Needs at least one granted domain agent (finance / ops data). */
  needsDomainAgent?: boolean;
  /** Opens the file picker first. */
  upload?: boolean;
}

export const QUICK_STARTS: readonly QuickStart[] = [
  {
    icon: "compare",
    title: "Compare performance",
    prompt: "Compare Q3 revenue to Q2 by business unit and highlight the biggest changes",
    needsDomainAgent: true,
  },
  {
    icon: "policy",
    title: "Find a policy",
    prompt: "Summarize our travel & expense policy for international trips",
  },
  {
    icon: "chart",
    title: "Chart a trend",
    prompt: "Chart monthly operating expenses for the last 12 months",
    needsDomainAgent: true,
  },
  {
    icon: "file",
    title: "Analyze a file",
    prompt: "Extract the key figures from the attached file and summarize them",
    upload: true,
  },
];

/** Quick starts this identity can actually use. */
export function availableQuickStarts(domainAgentCount: number): QuickStart[] {
  return QUICK_STARTS.filter((q) => !q.needsDomainAgent || domainAgentCount > 0);
}

export function greeting(hour: number): string {
  return hour >= 5 && hour < 12 ? "Good morning" : hour >= 12 && hour < 18 ? "Good afternoon" : "Good evening";
}
