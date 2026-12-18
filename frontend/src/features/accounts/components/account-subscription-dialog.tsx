import { useState } from "react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { AccountSubscriptionInfoRequestSchema } from "@/features/accounts/schemas";
import type { AccountSubscriptionInfoRequest, AccountSummary } from "@/features/accounts/schemas";

type Props = {
  account: AccountSummary;
  readOnly?: boolean;
  busy?: boolean;
  onSave: (accountId: string, payload: AccountSubscriptionInfoRequest) => Promise<unknown>;
};

// The parent keys this editor by accountId: drafts and late saves never cross accounts.
export function AccountSubscriptionDialog({ account, readOnly = false, busy = false, onSave }: Props) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [expiresOn, setExpiresOn] = useState("");
  const [url, setUrl] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const disabled = readOnly || busy || saving;

  return <>
    <Button type="button" variant="outline" disabled={disabled} onClick={() => {
      setExpiresOn(account.subscriptionExpiresOn ?? "");
      setUrl(account.sellerUrl ?? "");
      setError(null);
      setOpen(true);
    }}>{t("accounts.subscription.title")}</Button>
    <Dialog open={open} onOpenChange={(value) => { if (!saving) setOpen(value); }}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{t("accounts.subscription.title")}</DialogTitle>
          <DialogDescription>{t("accounts.subscription.description")}</DialogDescription>
        </DialogHeader>
        <form className="space-y-4" noValidate onSubmit={async (event) => {
          event.preventDefault();
          if (disabled) return;
          const result = AccountSubscriptionInfoRequestSchema.safeParse({ subscriptionExpiresOn: expiresOn || null, sellerUrl: url });
          if (!result.success) { setError(t("accounts.subscription.invalid")); return; }
          setSaving(true);
          setError(null);
          try {
            await onSave(account.accountId, result.data);
            setOpen(false);
          } catch (err) {
            setError(err instanceof Error ? err.message : t("accounts.subscription.saveFailed"));
          } finally { setSaving(false); }
        }}>
          <div className="space-y-2">
            <Label htmlFor="subscription-expires-on">{t("accounts.subscription.validThrough")}</Label>
            <Input id="subscription-expires-on" type="date" value={expiresOn} disabled={disabled} onChange={(e) => setExpiresOn(e.target.value)} />
          </div>
          <div className="space-y-2">
            <Label htmlFor="subscription-seller-url">{t("accounts.subscription.sellerUrl")}</Label>
            <Input id="subscription-seller-url" type="url" placeholder="https://…" maxLength={4096} value={url} disabled={disabled} onChange={(e) => setUrl(e.target.value)} />
          </div>
          {error ? <p role="alert" className="text-sm text-destructive">{error}</p> : null}
          <DialogFooter>
            <Button type="button" variant="outline" disabled={saving} onClick={() => setOpen(false)}>{t("common.cancel")}</Button>
            <Button type="submit" disabled={disabled}>{t("common.actions.save")}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  </>;
}
