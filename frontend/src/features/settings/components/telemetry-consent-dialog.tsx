import { ChevronRight } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useAuthStore } from "@/features/auth/hooks/use-auth";
import { TelemetryPayloadPreview } from "@/features/settings/components/telemetry-payload-preview";
import { useTelemetryConsent } from "@/features/settings/hooks/use-settings";
import type { TelemetryPreview } from "@/features/settings/schemas";
import { cn } from "@/lib/utils";

// Same published page the backend startup notice points operators to
// (TELEMETRY_FIELDS_DOCUMENTATION in app/modules/telemetry/scheduler.py).
const TELEMETRY_DOCS_URL = "https://soju06.github.io/codex-lb/telemetry/";

// Store only which installation the browser has already asked about.
function telemetryDismissalKey(instanceId: string): string {
  return `codex-lb.telemetry-consent-dismissed.${instanceId}`;
}

function wasDismissed(instanceId: string): boolean {
  try {
    return window.localStorage.getItem(telemetryDismissalKey(instanceId)) === "1";
  } catch {
    return false;
  }
}

function persistDismissed(instanceId: string): void {
  try {
    window.localStorage.setItem(telemetryDismissalKey(instanceId), "1");
  } catch {
    // A browser that refuses the write may ask again after a reload.
  }
}

type ShownNotice = {
  preview: TelemetryPreview;
  // A decided installation is only informed: its persisted decision stays as
  // recorded and the informational variant never writes consent back.
  undecided: boolean;
};

export function TelemetryConsentDialog() {
  const { t } = useTranslation();
  const canWrite = useAuthStore((state) => state.canWrite);
  const [shown, setShown] = useState<ShownNotice | null>(null);
  const [dismissed, setDismissed] = useState(false);
  const [payloadOpen, setPayloadOpen] = useState(false);
  const {
    telemetryConsentQuery,
    updateTelemetryConsentMutation,
    acknowledgeTelemetryNoticeMutation,
  } = useTelemetryConsent();

  const consent = telemetryConsentQuery.data;
  const shouldSkipForBrowserDismissal =
    canWrite &&
    consent?.state === "undecided" &&
    consent.preview !== null &&
    wasDismissed(consent.preview.heartbeat.instance_id);

  // The backend attaches the preview bodies only while a dialog is due: on
  // first entry while undecided, or once more when the transmitted schema grew
  // and this installation has not acknowledged the current notice version.
  // Latch the first preview so a refetch cannot close a decided operator's notice.
  if (
    shown === null &&
    consent !== undefined &&
    consent.source !== "env" &&
    consent.preview !== null &&
    !shouldSkipForBrowserDismissal
  ) {
    setShown({ preview: consent.preview, undecided: consent.state === "undecided" });
  }

  if (dismissed || shown === null) {
    return null;
  }

  const { preview, undecided } = shown;
  const canDecide = canWrite && undecided;
  const busy =
    updateTelemetryConsentMutation.isPending || acknowledgeTelemetryNoticeMutation.isPending;

  const decide = (enabled: boolean) => {
    updateTelemetryConsentMutation.mutate(
      { enabled },
      {
        onSuccess: () => {
          acknowledgeTelemetryNoticeMutation.mutate(consent?.notice_version ?? 0, {
            onSuccess: () => setDismissed(true),
          });
        },
      },
    );
  };

  const acknowledge = () => {
    if (!canWrite) {
      setDismissed(true);
      return;
    }
    acknowledgeTelemetryNoticeMutation.mutate(consent?.notice_version ?? 0, {
      onSuccess: () => setDismissed(true),
    });
  };

  // Dismissing an undecided prompt without a decision (ESC, backdrop, close
  // button) persists no consent decision; it only records that this browser
  // was asked for this installation.
  const dismiss = () => {
    if (canDecide) {
      persistDismissed(preview.heartbeat.instance_id);
    }
    setDismissed(true);
  };

  return (
    <Dialog
      open
      onOpenChange={(nextOpen) => {
        if (!nextOpen) {
          dismiss();
        }
      }}
    >
      <DialogContent className={cn(canDecide && !payloadOpen ? "sm:max-w-lg" : "sm:max-w-2xl")}>
        <DialogHeader>
          <DialogTitle>
            {!canWrite
              ? t("settings.telemetry.previewDialog.title")
              : undecided
                ? t("settings.telemetry.consentDialog.title")
                : t("settings.telemetry.noticeDialog.title")}
          </DialogTitle>
          <DialogDescription>
            {!canWrite
              ? t("settings.telemetry.previewDialog.description")
              : undecided
                ? t("settings.telemetry.consentDialog.description")
                : t("settings.telemetry.noticeDialog.description")}
          </DialogDescription>
        </DialogHeader>
        {canDecide ? (
          <div className="space-y-3">
            <p className="text-sm text-muted-foreground">{t("settings.telemetry.retentionNotice")}</p>
            <Collapsible open={payloadOpen} onOpenChange={setPayloadOpen}>
              <div className="flex items-center justify-between gap-3">
                <CollapsibleTrigger asChild>
                  <Button type="button" variant="ghost" size="sm" className="h-8 gap-1 px-2 text-xs">
                    <ChevronRight
                      className={cn("h-3.5 w-3.5 transition-transform", payloadOpen && "rotate-90")}
                      aria-hidden="true"
                    />
                    {t("settings.telemetry.consentDialog.viewPayload")}
                  </Button>
                </CollapsibleTrigger>
                <a
                  href={TELEMETRY_DOCS_URL}
                  target="_blank"
                  rel="noreferrer"
                  className="text-xs text-muted-foreground underline underline-offset-2"
                >
                  {t("settings.telemetry.consentDialog.docsLink")}
                </a>
              </div>
              <CollapsibleContent className="pt-2">
                <TelemetryPayloadPreview preview={preview} />
              </CollapsibleContent>
            </Collapsible>
          </div>
        ) : (
          <div className="space-y-3">
            <p className="text-sm text-muted-foreground">
              {t("settings.telemetry.consentDialog.categories")}
            </p>
            <p className="text-sm text-muted-foreground">{t("settings.telemetry.retentionNotice")}</p>
            <p className="text-sm font-medium">{t("settings.telemetry.consentDialog.payloadLabel")}</p>
            <TelemetryPayloadPreview preview={preview} />
            <p className="text-sm">
              <a
                href={TELEMETRY_DOCS_URL}
                target="_blank"
                rel="noreferrer"
                className="text-primary underline underline-offset-2"
              >
                {t("settings.telemetry.consentDialog.docsLink")}
              </a>
            </p>
          </div>
        )}
        <DialogFooter>
          {canDecide ? (
            <>
              <Button type="button" variant="outline" disabled={busy} onClick={() => decide(false)}>
                {t("settings.telemetry.consentDialog.disable")}
              </Button>
              <Button type="button" variant="outline" disabled={busy} onClick={() => decide(true)}>
                {t("settings.telemetry.consentDialog.keepEnabled")}
              </Button>
            </>
          ) : (
            <Button type="button" variant="outline" disabled={busy} onClick={acknowledge}>
              {t("settings.telemetry.noticeDialog.acknowledge")}
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
