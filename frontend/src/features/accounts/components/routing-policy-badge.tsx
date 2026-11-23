import { Flame, Shield } from "lucide-react";
import { useTranslation } from "react-i18next";

import { Badge } from "@/components/ui/badge";
import type { AccountRoutingPolicy } from "@/features/accounts/schemas";

export function RoutingPolicyBadge({
  policy,
  label,
}: {
  policy: AccountRoutingPolicy | undefined;
  label?: string;
}) {
  const { t } = useTranslation();
  if (policy !== "burn_first" && policy !== "preserve") {
    return (
      <Badge variant="outline" className="shrink-0 px-1.5 text-[11px] text-muted-foreground">
        {t("common.routingPolicies.normal")}
      </Badge>
    );
  }

  const burnFirst = policy === "burn_first";
  const Icon = burnFirst ? Flame : Shield;
  const policyLabel = burnFirst ? t("common.routingPolicies.burnFirst") : t("common.routingPolicies.preserve");
  const tone = burnFirst
    ? "border-amber-300 bg-amber-50 text-amber-700 dark:border-amber-500/30 dark:bg-amber-500/10 dark:text-amber-300"
    : "border-sky-300 bg-sky-50 text-sky-700 dark:border-sky-500/30 dark:bg-sky-500/10 dark:text-sky-300";

  return (
    <Badge
      variant="outline"
      className={`max-w-full shrink-0 gap-1 px-1.5 text-[11px] ${tone}`}
      title={label === undefined ? undefined : policyLabel}
    >
      <Icon className="h-3 w-3 shrink-0" aria-hidden="true" />
      {label === undefined ? policyLabel : <span className="min-w-0 truncate">{label}</span>}
    </Badge>
  );
}
