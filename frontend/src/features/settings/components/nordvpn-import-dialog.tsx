import type { TFunction } from "i18next";
import { Globe, Loader2, RefreshCw, Search } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { toast } from "sonner";

import { AlertMessage } from "@/components/alert-message";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { getNordVpnCatalog, getNordVpnDetection, importNordVpn, testNordVpnProxy } from "@/features/settings/api";
import type {
  NordVpnCatalog,
  NordVpnCountry,
  NordVpnDetection,
  NordVpnImportServer,
  NordVpnServer,
  NordVpnTestResponse,
} from "@/features/settings/schemas";
import { ApiError } from "@/lib/api-client";
import { cn } from "@/lib/utils";

const NORDVPN_CREDENTIALS_URL =
  "https://my.nordaccount.com/dashboard/nordvpn/manual-configuration/service-credentials/";
const VISIBLE_SERVER_LIMIT = 250;

const ERROR_KEYS: Record<string, string> = {
  nordvpn_credentials_required: "upstreamProxy.nordvpn.errors.credentialsRequired",
  nordvpn_invalid_proxy_host: "upstreamProxy.nordvpn.errors.invalidHost",
  invalid_proxy_username: "upstreamProxy.nordvpn.errors.invalidUsername",
  nordvpn_proxy_auth_failed: "upstreamProxy.nordvpn.errors.authFailed",
  nordvpn_unreachable: "upstreamProxy.nordvpn.errors.unreachable",
  nordvpn_catalog_unavailable: "upstreamProxy.nordvpn.errors.catalogUnavailable",
  permission_required: "upstreamProxy.nordvpn.errors.permission",
};

function nordVpnErrorMessage(error: unknown, t: TFunction, fallback: string): string {
  if (error instanceof ApiError) {
    const key = ERROR_KEYS[error.code];
    if (key) {
      return t(key);
    }
    return error.message || fallback;
  }
  return fallback;
}

function initialCountryCode(catalog: NordVpnCatalog): string {
  const codes = new Set(catalog.countries.map((country) => country.code));
  const language = typeof navigator === "undefined" ? "" : navigator.language;
  const region = language.split("-")[1]?.toUpperCase();
  for (const candidate of [region, "US", catalog.countries[0]?.code]) {
    if (candidate && codes.has(candidate)) {
      return candidate;
    }
  }
  return "";
}

function serverMatchesQuery(server: NordVpnServer, query: string): boolean {
  if (!query) {
    return true;
  }
  return [
    server.server,
    server.name,
    server.hostname,
    server.proxyHost,
    server.city ?? "",
    server.country,
    server.countryCode,
  ].some((field) => field.toLowerCase().includes(query));
}

export type NordVpnImportDialogProps = {
  open: boolean;
  busy: boolean;
  onOpenChange: (open: boolean) => void;
  onImported: () => void;
};

function NordVpnImportDialogBody({
  busy,
  onOpenChange,
  onImported,
  onBusyChange,
}: Omit<NordVpnImportDialogProps, "open"> & { onBusyChange: (busy: boolean) => void }) {
  const { t } = useTranslation();
  const mountedRef = useRef(true);
  const [detection, setDetection] = useState<NordVpnDetection | null>(null);
  const [detectionError, setDetectionError] = useState(false);
  const [catalog, setCatalog] = useState<NordVpnCatalog | null>(null);
  const [catalogLoading, setCatalogLoading] = useState(true);
  const [catalogError, setCatalogError] = useState(false);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [selectedCountryCode, setSelectedCountryCode] = useState("");
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState<Record<string, NordVpnImportServer>>({});
  const [createPool, setCreatePool] = useState(true);
  const [poolName, setPoolName] = useState("NordVPN");
  const [testing, setTesting] = useState(false);
  const [importing, setImporting] = useState(false);
  const [testResult, setTestResult] = useState<NordVpnTestResponse | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const localBusy = testing || importing;
  const disabled = busy || localBusy;

  const retryCatalog = useCallback(async () => {
    setCatalogLoading(true);
    setCatalogError(false);
    try {
      const result = await getNordVpnCatalog();
      if (!mountedRef.current) return;
      setCatalog(result);
    } catch {
      if (mountedRef.current) {
        setCatalogError(true);
      }
    } finally {
      if (mountedRef.current) {
        setCatalogLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    let cancelled = false;
    void getNordVpnDetection()
      .then((result) => {
        if (!cancelled) {
          setDetection(result);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setDetectionError(true);
        }
      });
    void getNordVpnCatalog()
      .then((result) => {
        if (!cancelled) {
          setCatalog(result);
          setCatalogError(false);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setCatalogError(true);
        }
      })
      .finally(() => {
        if (!cancelled) {
          setCatalogLoading(false);
        }
      });
    return () => {
      cancelled = true;
      mountedRef.current = false;
    };
  }, []);

  const defaultCountryCode = useMemo(
    () => (catalog ? initialCountryCode(catalog) : ""),
    [catalog],
  );
  const countryCode =
    selectedCountryCode && catalog?.countries.some((country) => country.code === selectedCountryCode)
      ? selectedCountryCode
      : defaultCountryCode;
  const currentCountry = useMemo<NordVpnCountry | null>(
    () => catalog?.countries.find((country) => country.code === countryCode) ?? null,
    [catalog, countryCode],
  );
  const normalizedQuery = query.trim().toLowerCase();
  const visibleServers = useMemo(
    () => (currentCountry?.servers ?? []).filter((server) => serverMatchesQuery(server, normalizedQuery)),
    [currentCountry, normalizedQuery],
  );
  const displayedServers = useMemo(
    () => visibleServers.slice(0, VISIBLE_SERVER_LIMIT),
    [visibleServers],
  );
  const selectedServers = useMemo(() => Object.values(selected), [selected]);
  const selectedCount = selectedServers.length;

  const detectedSaved = detection?.credentialsSource === "saved";
  const typedUsername = username.trim();
  const typedPassword = password.trim();
  const partialCredentials = (typedUsername.length > 0) !== (typedPassword.length > 0);
  const credentialsReady =
    !partialCredentials &&
    ((typedUsername.length > 0 && typedPassword.length > 0) || detectedSaved);
  const poolNameInvalid = createPool && poolName.trim().length === 0;
  const canTest =
    credentialsReady &&
    !disabled &&
    !catalogLoading &&
    (selectedCount > 0 || Boolean(currentCountry?.servers.length));
  const canImport = credentialsReady && !disabled && !poolNameInvalid && selectedCount > 0;

  const toggleServer = useCallback((server: NordVpnServer) => {
    setSelected((previous) => {
      const next = { ...previous };
      if (next[server.proxyHost]) {
        delete next[server.proxyHost];
      } else {
        next[server.proxyHost] = {
          proxyHost: server.proxyHost,
          countryCode: server.countryCode,
          city: server.city,
        };
      }
      return next;
    });
  }, []);

  const selectCurrentCountry = useCallback(() => {
    if (!currentCountry) return;
    setSelected((previous) => {
      const next = { ...previous };
      for (const server of currentCountry.servers) {
        next[server.proxyHost] = {
          proxyHost: server.proxyHost,
          countryCode: server.countryCode,
          city: server.city,
        };
      }
      return next;
    });
  }, [currentCountry]);

  const clearSelection = useCallback(() => {
    setSelected({});
  }, []);

  const handleTest = useCallback(async () => {
    if (!credentialsReady || disabled) return;
    const targetHost =
      selectedServers[0]?.proxyHost ?? currentCountry?.servers[0]?.proxyHost;
    if (!targetHost) return;
    setTesting(true);
    onBusyChange(true);
    setActionError(null);
    setTestResult(null);
    try {
      const result = await testNordVpnProxy({
        ...(typedUsername && typedPassword
          ? { username: typedUsername, password: typedPassword }
          : { username: null, password: null }),
        proxyHost: targetHost,
      });
      if (!mountedRef.current) return;
      setTestResult(result);
    } catch (error) {
      if (!mountedRef.current) return;
      setActionError(
        nordVpnErrorMessage(error, t, t("upstreamProxy.nordvpn.errors.generic")),
      );
    } finally {
      if (mountedRef.current) {
        setTesting(false);
        onBusyChange(false);
      }
    }
  }, [
    credentialsReady,
    currentCountry,
    disabled,
    onBusyChange,
    selectedServers,
    t,
    typedPassword,
    typedUsername,
  ]);

  const handleImport = useCallback(async () => {
    if (!credentialsReady || disabled || selectedCount === 0) return;
    if (poolNameInvalid) {
      setActionError(t("upstreamProxy.nordvpn.pool.nameRequired"));
      return;
    }
    setImporting(true);
    onBusyChange(true);
    setActionError(null);
    const trimmedPoolName = poolName.trim();
    try {
      const result = await importNordVpn({
        ...(typedUsername && typedPassword
          ? { username: typedUsername, password: typedPassword }
          : { username: null, password: null }),
        servers: selectedServers,
        poolName: createPool ? trimmedPoolName : null,
      });
      if (!mountedRef.current) return;
      if (result.imported.length === 0) {
        setActionError(
          t("upstreamProxy.nordvpn.import.nothing", {
            count: result.skippedCount,
          }),
        );
        onImported();
        return;
      }
      const parts = [
        t("upstreamProxy.nordvpn.import.success", {
          count: result.imported.length,
        }),
      ];
      if (result.skippedCount > 0) {
        parts.push(
          t("upstreamProxy.nordvpn.import.skipped", {
            count: result.skippedCount,
          }),
        );
      }
      if (result.poolId) {
        parts.push(
          t("upstreamProxy.nordvpn.import.poolCreated", {
            pool: trimmedPoolName,
          }),
        );
      }
      toast.success(parts.join(" "));
      onImported();
      onOpenChange(false);
    } catch (error) {
      if (!mountedRef.current) return;
      setActionError(
        nordVpnErrorMessage(error, t, t("upstreamProxy.nordvpn.errors.generic")),
      );
    } finally {
      if (mountedRef.current) {
        setImporting(false);
        onBusyChange(false);
      }
    }
  }, [
    createPool,
    credentialsReady,
    disabled,
    onBusyChange,
    onImported,
    onOpenChange,
    poolName,
    poolNameInvalid,
    selectedCount,
    selectedServers,
    t,
    typedPassword,
    typedUsername,
  ]);

  return (
    <DialogContent className="flex max-h-[88vh] max-w-[calc(100%-2rem)] flex-col gap-4 sm:max-w-3xl">
      <DialogHeader>
        <DialogTitle className="flex items-center gap-2">
          <Globe className="size-5" aria-hidden="true" />
          {t("upstreamProxy.nordvpn.title")}
        </DialogTitle>
        <DialogDescription>{t("upstreamProxy.nordvpn.description")}</DialogDescription>
      </DialogHeader>

      <div className="min-h-0 flex-1 space-y-4 overflow-y-auto pr-1">
        <section className="rounded-lg border bg-muted/30 p-3 text-sm">
          {detection === null && !detectionError ? (
            <span className="text-muted-foreground">{t("upstreamProxy.nordvpn.detection.loading")}</span>
          ) : null}
          {detectionError ? (
            <span className="text-muted-foreground">{t("upstreamProxy.nordvpn.detection.failed")}</span>
          ) : null}
          {detection ? (
            <div className="flex items-center gap-2 font-medium">
              <span
                aria-hidden="true"
                className={cn(
                  "size-2 shrink-0 rounded-full",
                  detectedSaved ? "bg-emerald-500" : "bg-muted-foreground/50",
                )}
              />
              {detectedSaved
                ? t("upstreamProxy.nordvpn.detection.saved")
                : t("upstreamProxy.nordvpn.detection.none")}
            </div>
          ) : null}
        </section>

        <section className="space-y-2">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-sm font-medium">{t("upstreamProxy.nordvpn.credentials.title")}</h3>
            <a
              href={NORDVPN_CREDENTIALS_URL}
              target="_blank"
              rel="noreferrer"
              className="text-xs text-primary underline-offset-4 hover:underline"
            >
              {t("upstreamProxy.nordvpn.credentials.link")}
            </a>
          </div>
          <p className="text-xs text-muted-foreground">
            {t("upstreamProxy.nordvpn.credentials.description")}
          </p>
          {detectedSaved ? (
            <p className="text-xs text-muted-foreground">
              {t("upstreamProxy.nordvpn.credentials.savedHint")}
            </p>
          ) : null}
          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-1.5">
              <Label htmlFor="nordvpn-username">{t("upstreamProxy.nordvpn.credentials.username")}</Label>
              <Input
                id="nordvpn-username"
                value={username}
                onChange={(event) => {
                  setUsername(event.target.value);
                  setTestResult(null);
                }}
                autoComplete="off"
                autoCapitalize="none"
                spellCheck={false}
                disabled={disabled}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="nordvpn-password">{t("upstreamProxy.nordvpn.credentials.password")}</Label>
              <Input
                id="nordvpn-password"
                type="password"
                value={password}
                onChange={(event) => {
                  setPassword(event.target.value);
                  setTestResult(null);
                }}
                autoComplete="new-password"
                disabled={disabled}
              />
            </div>
          </div>
          {partialCredentials ? (
            <p className="text-xs text-destructive">
              {t("upstreamProxy.nordvpn.credentials.partial")}
            </p>
          ) : null}
        </section>

        <section className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-sm font-medium">{t("upstreamProxy.nordvpn.catalog.title")}</h3>
            {catalog ? (
              <span className="text-xs text-muted-foreground">
                {t("upstreamProxy.nordvpn.catalog.summary", {
                  countries: catalog.countries.length,
                  servers: catalog.totalServers,
                })}
              </span>
            ) : null}
          </div>

          {catalogLoading ? (
            <div className="flex items-center gap-2 rounded-lg border p-4 text-sm text-muted-foreground">
              <RefreshCw className="size-4 animate-spin" aria-hidden="true" />
              {t("upstreamProxy.nordvpn.catalog.loading")}
            </div>
          ) : null}

          {!catalogLoading && catalogError ? (
            <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border p-4 text-sm">
              <span className="text-muted-foreground">{t("upstreamProxy.nordvpn.catalog.error")}</span>
              <Button
                type="button"
                size="sm"
                variant="outline"
                className="gap-2"
                disabled={disabled}
                onClick={() => void retryCatalog()}
              >
                <RefreshCw className="size-4" aria-hidden="true" />
                {t("upstreamProxy.nordvpn.catalog.retry")}
              </Button>
            </div>
          ) : null}

          {!catalogLoading && !catalogError && catalog ? (
            <>
              <div className="grid gap-3 sm:grid-cols-2">
                <div className="space-y-1.5">
                  <Label htmlFor="nordvpn-country">{t("upstreamProxy.nordvpn.catalog.country")}</Label>
                  <Select value={countryCode} onValueChange={setSelectedCountryCode} disabled={disabled}>
                    <SelectTrigger
                      id="nordvpn-country"
                      className="w-full"
                      aria-label={t("upstreamProxy.nordvpn.catalog.country")}
                    >
                      <SelectValue placeholder={t("upstreamProxy.nordvpn.catalog.countryPlaceholder")} />
                    </SelectTrigger>
                    <SelectContent>
                      {catalog.countries.map((country) => (
                        <SelectItem key={country.code} value={country.code}>
                          <span className="flex min-w-0 items-center gap-2">
                            <span className="truncate">{country.name}</span>
                            <span className="shrink-0 text-xs text-muted-foreground">
                              {t("upstreamProxy.nordvpn.catalog.countryCount", {
                                count: country.serverCount,
                              })}
                            </span>
                          </span>
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="nordvpn-server-search">{t("upstreamProxy.nordvpn.catalog.search")}</Label>
                  <div className="relative">
                    <Search
                      aria-hidden="true"
                      className="pointer-events-none absolute top-1/2 left-3 size-4 -translate-y-1/2 text-muted-foreground"
                    />
                    <Input
                      id="nordvpn-server-search"
                      className="pl-8"
                      value={query}
                      onChange={(event) => setQuery(event.target.value)}
                      placeholder={t("upstreamProxy.nordvpn.catalog.searchPlaceholder")}
                      autoCapitalize="none"
                      spellCheck={false}
                      disabled={disabled}
                    />
                  </div>
                </div>
              </div>

              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-xs text-muted-foreground">
                  {currentCountry
                    ? t("upstreamProxy.nordvpn.catalog.serverCount", {
                        count: currentCountry.serverCount,
                        country: currentCountry.name,
                      })
                    : null}
                </span>
                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    className="h-8 text-xs"
                    onClick={selectCurrentCountry}
                    disabled={!currentCountry || disabled}
                    aria-label={
                      currentCountry
                        ? t("upstreamProxy.nordvpn.catalog.selectAllAria", {
                            country: currentCountry.name,
                          })
                        : t("upstreamProxy.nordvpn.catalog.selectAll")
                    }
                  >
                    {t("upstreamProxy.nordvpn.catalog.selectAll")}
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    className="h-8 text-xs"
                    onClick={clearSelection}
                    disabled={selectedCount === 0 || disabled}
                  >
                    {t("upstreamProxy.nordvpn.catalog.clear")}
                  </Button>
                </div>
              </div>

              <div className="max-h-64 overflow-y-auto rounded-md border p-1">
                {visibleServers.length === 0 ? (
                  <div className="p-4 text-xs text-muted-foreground">
                    {t("upstreamProxy.nordvpn.catalog.noResults")}
                  </div>
                ) : (
                  <div
                    className="space-y-0.5"
                    role="group"
                    aria-label={
                      currentCountry
                        ? t("upstreamProxy.nordvpn.catalog.listLabel", {
                            country: currentCountry.name,
                          })
                        : undefined
                    }
                  >
                    {displayedServers.map((server) => {
                      const checkboxId = `nordvpn-server-${server.proxyHost}`;
                      return (
                        <div
                          key={server.proxyHost}
                          className="flex items-start gap-3 rounded-md px-2 py-2 text-xs hover:bg-muted/60"
                        >
                          <Checkbox
                            id={checkboxId}
                            className="mt-0.5"
                            checked={Boolean(selected[server.proxyHost])}
                            disabled={disabled}
                            aria-label={t("upstreamProxy.nordvpn.server.selectLabel", {
                              server: server.server,
                            })}
                            onCheckedChange={() => toggleServer(server)}
                          />
                          <label htmlFor={checkboxId} className="min-w-0 flex-1 cursor-pointer">
                            <span className="flex items-center justify-between gap-3">
                              <span className="truncate font-medium text-foreground">{server.server}</span>
                              <span className="shrink-0 text-muted-foreground">
                                {t("upstreamProxy.nordvpn.catalog.load", { load: server.load })}
                              </span>
                            </span>
                            <span className="block truncate text-muted-foreground">
                              {server.city ? `${server.city} · ` : ""}
                              {server.proxyHost}
                            </span>
                          </label>
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
              {visibleServers.length > displayedServers.length ? (
                <p className="text-xs text-muted-foreground">
                  {t("upstreamProxy.nordvpn.catalog.showingFirst", {
                    shown: displayedServers.length,
                    total: visibleServers.length,
                  })}
                </p>
              ) : null}
            </>
          ) : null}
        </section>

        <section className="space-y-2 rounded-lg border p-3">
          <div className="flex items-start gap-2">
            <Checkbox
              id="nordvpn-create-pool"
              checked={createPool}
              disabled={disabled}
              onCheckedChange={(checked) => setCreatePool(checked === true)}
            />
            <div className="space-y-1">
              <Label htmlFor="nordvpn-create-pool">{t("upstreamProxy.nordvpn.pool.create")}</Label>
              <p className="text-xs text-muted-foreground">{t("upstreamProxy.nordvpn.pool.help")}</p>
            </div>
          </div>
          {createPool ? (
            <div className="space-y-1.5">
              <Label htmlFor="nordvpn-pool-name">{t("upstreamProxy.nordvpn.pool.name")}</Label>
              <Input
                id="nordvpn-pool-name"
                value={poolName}
                onChange={(event) => setPoolName(event.target.value)}
                placeholder={t("upstreamProxy.nordvpn.pool.placeholders.name")}
                autoComplete="off"
                disabled={disabled}
                aria-invalid={poolNameInvalid}
              />
              {poolNameInvalid ? (
                <p className="text-xs text-destructive">{t("upstreamProxy.nordvpn.pool.nameRequired")}</p>
              ) : null}
            </div>
          ) : null}
        </section>

        {testResult ? (
          <AlertMessage variant="success">
            {t("upstreamProxy.nordvpn.test.success", {
              ip: testResult.ip,
              server: testResult.server,
              elapsed: testResult.elapsedMs,
            })}
          </AlertMessage>
        ) : null}
        {actionError ? <AlertMessage variant="error">{actionError}</AlertMessage> : null}
      </div>

      <DialogFooter className="flex flex-wrap items-center justify-between gap-2 sm:justify-between">
        <span className="text-xs text-muted-foreground">
          {t("upstreamProxy.nordvpn.catalog.selected", { count: selectedCount })}
        </span>
        <div className="flex flex-wrap items-center justify-end gap-2">
          <Button type="button" variant="outline" onClick={() => onOpenChange(false)} disabled={disabled}>
            {t("upstreamProxy.nordvpn.actions.cancel")}
          </Button>
          <Button type="button" variant="outline" onClick={() => void handleTest()} disabled={!canTest}>
            {testing ? <Loader2 className="size-3.5 animate-spin" aria-hidden="true" /> : null}
            {testing ? t("upstreamProxy.nordvpn.actions.testing") : t("upstreamProxy.nordvpn.actions.test")}
          </Button>
          <Button type="button" onClick={() => void handleImport()} disabled={!canImport}>
            {importing ? <Loader2 className="size-3.5 animate-spin" aria-hidden="true" /> : null}
            {importing
              ? t("upstreamProxy.nordvpn.actions.importing")
              : t("upstreamProxy.nordvpn.actions.import")}
          </Button>
        </div>
      </DialogFooter>
    </DialogContent>
  );
}

export function NordVpnImportDialog({
  open,
  busy,
  onOpenChange,
  onImported,
}: NordVpnImportDialogProps) {
  const [localBusy, setLocalBusy] = useState(false);
  return (
    <Dialog
      open={open}
      onOpenChange={(nextOpen) => {
        if (!nextOpen && (busy || localBusy)) {
          return;
        }
        if (nextOpen) {
          setLocalBusy(false);
        }
        onOpenChange(nextOpen);
      }}
    >
      {open ? (
        <NordVpnImportDialogBody
          busy={busy}
          onOpenChange={onOpenChange}
          onImported={onImported}
          onBusyChange={setLocalBusy}
        />
      ) : null}
    </Dialog>
  );
}
