import { differenceInCalendarDays, format, parseISO } from "date-fns";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";

type Props = { expiresOn?: string | null; sellerUrl?: string | null; compact?: boolean };

export function AccountSubscriptionInfo({ expiresOn, sellerUrl, compact = false }: Props) {
  const { t } = useTranslation();
  const [now, setNow] = useState(() => new Date());

  useEffect(() => {
    if (!expiresOn) return;
    let timer: ReturnType<typeof setTimeout>;
    const refresh = () => {
      const current = new Date();
      setNow(current);
      clearTimeout(timer);
      const tomorrow = new Date(current.getFullYear(), current.getMonth(), current.getDate() + 1);
      timer = setTimeout(refresh, tomorrow.getTime() - current.getTime() + 50);
    };
    const onVisible = () => { if (!document.hidden) refresh(); };
    refresh();
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [expiresOn]);

  if (!expiresOn && !sellerUrl) return null;
  const date = expiresOn ? parseISO(expiresOn) : null;
  const days = date ? differenceInCalendarDays(date, now) : null;
  const formatted = date ? format(date, "dd.MM.yyyy") : null;
  const label = days === null ? null : days < 0
    ? t("accounts.subscription.expired", { date: formatted })
    : t("accounts.subscription.until", { date: formatted }) + " · " + (days === 0
      ? t("accounts.subscription.lastDay") : t("accounts.subscription.daysLeft", { count: days }));

  return (
    <div className={`flex min-w-0 items-center gap-1 text-muted-foreground ${compact ? "text-[10px]" : "text-xs"}`}>
      {label ? <span className={`min-w-0 break-words ${days !== null && days >= 0 && days <= 5 ? "rounded bg-red-500/10 px-1 font-bold text-red-600 dark:text-red-400" : ""}`}>{label}</span> : null}
      {sellerUrl ? (
        <a href={sellerUrl} target="_blank" rel="noopener noreferrer"
          aria-label={t("accounts.subscription.openSeller")} title={t("accounts.subscription.openSeller")}
          className={`inline-flex shrink-0 items-center justify-center rounded font-medium text-primary hover:bg-primary/10 focus-visible:outline-2 focus-visible:outline-ring ${compact ? "size-5 text-sm pointer-coarse:size-7" : "size-8 border border-primary/30 text-base pointer-coarse:size-11"}`}>
          <span aria-hidden="true">↗</span>
        </a>
      ) : null}
    </div>
  );
}
