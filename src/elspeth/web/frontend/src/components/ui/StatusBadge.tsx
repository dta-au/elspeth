import type { HTMLAttributes, ReactNode } from "react";

import { Icon, type IconName } from "./Icon";

export interface StatusBadgeProps extends HTMLAttributes<HTMLSpanElement> {
  status?:
    | "pending" | "running" | "completed" | "completed_with_failures"
    | "failed" | "empty" | "cancelled" | "cancelling";
  children?: ReactNode;
}

const STATUS_ICONS: Partial<Record<NonNullable<StatusBadgeProps["status"]>, IconName>> = {
  completed_with_failures: "status-warning",
  empty: "status-empty",
};

export function StatusBadge({ status = "pending", className = "", children, ...rest }: StatusBadgeProps) {
  // completed_with_failures is NOT aliased to completed (elspeth-cd885f4c4d):
  // the progress bar, the app toast and the Run-tab dot all render it in the
  // warning family, and the badge was the sole surface calling a partial
  // failure an unqualified success. It keeps its own class (shared.css) in
  // the same warning family, plus the warning icon.
  const colorKey = status === "cancelling" ? "cancelled" : status;
  const cls = ["status-badge", `status-badge-${colorKey}`, className].filter(Boolean).join(" ");
  const icon = STATUS_ICONS[status];
  return (
    <span className={cls} {...rest}>
      {icon && <Icon name={icon} width="1em" height="1em" />}
      {children ?? status}
    </span>
  );
}
