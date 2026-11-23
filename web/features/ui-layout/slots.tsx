"use client";

import { useUiLayout } from "@/hooks/useUiLayout";
import Link from "next/link";
import { useTranslation } from "react-i18next";
import { scopedUrl } from "@/lib/workspace-scope";
import type { UiLayout } from "@/lib/ui-layout";
import { classicSlots } from "./classic";
import { modernSlots } from "./modern";
import type { SidebarShellProps, UiLayoutSlots } from "./types";

const UI_LAYOUT_SLOTS: Record<UiLayout, UiLayoutSlots> = {
  classic: classicSlots,
  modern: modernSlots,
};

function useSlots(): UiLayoutSlots {
  return UI_LAYOUT_SLOTS[useUiLayout()];
}

// Shared code renders these and never the variants' components directly.

export function LayoutSidebarShell(props: SidebarShellProps) {
  const { SidebarShell } = useSlots();
  return <SidebarShell {...props} />;
}

export function LayoutPageBar() {
  const { PageBar } = useSlots();
  return PageBar ? <PageBar /> : null;
}

export function LayoutLearningHome() {
  const { LearningHome } = useSlots();
  const { t } = useTranslation();
  return <><nav className="px-4 pt-4" aria-label={t("Learning tasks")}><Link className="inline-flex rounded-lg border px-4 py-2 text-sm font-medium" href={scopedUrl("/learning/today")}>{t("Learning tasks")}</Link></nav><LearningHome /></>;
}
