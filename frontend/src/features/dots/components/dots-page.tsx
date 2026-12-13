import { useCallback, useEffect, useRef, useState } from "react";
import {
  Bot,
  Check,
  Copy,
  ExternalLink,
  Layers,
  Link2,
  Loader2,
  PlugZap,
  RefreshCw,
  Send,
  Settings2,
  Sparkles,
  Trash2,
  Unplug,
  X,
  Zap,
} from "lucide-react";
import { toast } from "sonner";

type DotSlot = {
  slotKey: string;
  accountId: string;
  label: string;
  email: string;
  displayName: string;
  planType: string;
  accountStatus: string;
  connectionStatus: "ready" | "busy" | "oauth_connected" | "disconnected";
  oauthConnected: boolean;
  subscribed: boolean;
  subscriptionCount: number;
  activeRequests: number;
  clientId: string;
  redirectUri: string;
  mcpUrl: string;
  authorizeUrl: string;
  tokenUrl: string;
  scopes: string;
  subscribePrompt: string;
  usage: {
    primaryRemainingPercent: number | null;
    secondaryRemainingPercent: number | null;
    monthlyRemainingPercent: number | null;
  };
  resetAtPrimary: string | null;
  resetAtSecondary: string | null;
  capacityCreditsPrimary: number | null;
  remainingCreditsPrimary: number | null;
  capacityCreditsSecondary: number | null;
  remainingCreditsSecondary: number | null;
};

type DotsOverview = {
  config: {
    publicBaseUrl: string;
    ownerKey: string;
    apiKey: string;
  };
  tunnel: {
    available: boolean;
    running: boolean;
    starting: boolean;
    publicUrl: string | null;
    error: string | null;
  };
  summary: {
    totalSlots: number;
    readySlots: number;
    activeRequests: number;
  };
  slots: DotSlot[];
};

type DotProgress = {
  text: string;
  idempotency_key: string;
  created_at: number;
};

type DotMessage = {
  request_id: string;
  slot_key: string;
  account_id: string;
  account_email: string;
  direction: "outbound" | "push";
  channel: string;
  prompt_text: string;
  status: "pending" | "in_progress" | "completed" | "cancelled" | "failed";
  progress: DotProgress[];
  reply_text: string | null;
  error_message: string | null;
  created_at: number;
  updated_at: number;
};

const SLOT_ACCENTS = [
  {
    ring: "from-emerald-400 to-teal-500",
    glow: "shadow-emerald-500/30",
    pill: "bg-emerald-500/15 text-emerald-500 border-emerald-500/30",
    dot: "bg-emerald-500",
  },
  {
    ring: "from-sky-400 to-indigo-500",
    glow: "shadow-sky-500/30",
    pill: "bg-sky-500/15 text-sky-500 border-sky-500/30",
    dot: "bg-sky-500",
  },
  {
    ring: "from-violet-400 to-fuchsia-500",
    glow: "shadow-violet-500/30",
    pill: "bg-violet-500/15 text-violet-500 border-violet-500/30",
    dot: "bg-violet-500",
  },
];

function accentFor(slotKey: string) {
  const idx = Math.max(0, (parseInt(slotKey, 10) || 1) - 1) % SLOT_ACCENTS.length;
  return SLOT_ACCENTS[idx];
}

function readCookie(name: string): string | null {
  const match = document.cookie.match(new RegExp(`(?:^|; )${name}=([^;]*)`));
  return match ? decodeURIComponent(match[1]) : null;
}

async function dotsFetch<T>(url: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers);
  if (init?.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const csrf = readCookie("codex_lb_csrf");
  if (csrf && init?.method && init.method !== "GET") {
    headers.set("X-CSRF-Token", csrf);
  }
  const res = await fetch(url, { credentials: "include", ...init, headers });
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    try {
      const err = await res.json();
      msg = err?.detail || err?.error?.message || msg;
    } catch {
      // ignore
    }
    throw new Error(msg);
  }
  return (await res.json()) as T;
}

function formatReset(iso: string | null): string {
  if (!iso) return "—";
  const diffMs = new Date(iso).getTime() - Date.now();
  if (Number.isNaN(diffMs) || diffMs <= 0) return "ahora";
  const mins = Math.floor(diffMs / 60000);
  const days = Math.floor(mins / 1440);
  const hrs = Math.floor((mins % 1440) / 60);
  const remMins = mins % 60;
  if (days > 0) return `${days}d ${hrs}h`;
  if (hrs > 0) return `${hrs}h ${remMins}m`;
  return `${remMins}m`;
}

function pctBarColor(pct: number | null): string {
  if (pct === null) return "bg-muted-foreground/30";
  if (pct >= 50) return "bg-emerald-500";
  if (pct >= 20) return "bg-amber-500";
  return "bg-rose-500";
}

function DotOrb({
  slotKey,
  status,
  size = "md",
}: {
  slotKey: string;
  status: DotSlot["connectionStatus"];
  size?: "sm" | "md" | "lg";
}) {
  const accent = accentFor(slotKey);
  const dims = size === "lg" ? "h-11 w-11" : size === "sm" ? "h-7 w-7" : "h-9 w-9";
  const iconSize = size === "lg" ? "h-5 w-5" : size === "sm" ? "h-3.5 w-3.5" : "h-4 w-4";
  const online = status === "ready" || status === "busy";

  return (
    <div className={`relative inline-flex shrink-0 items-center justify-center rounded-full ${dims}`}>
      {status === "busy" && (
        <span className={`absolute inset-0 animate-ping rounded-full bg-gradient-to-tr ${accent.ring} opacity-35`} />
      )}
      <div
        className={`relative flex h-full w-full items-center justify-center rounded-full border ${
          online
            ? `border-transparent bg-gradient-to-tr ${accent.ring} text-white shadow-md ${accent.glow}`
            : status === "oauth_connected"
              ? "border-sky-500/40 bg-sky-500/15 text-sky-500"
              : "border-border bg-muted/70 text-muted-foreground"
        }`}
      >
        <Bot className={iconSize} />
      </div>
      <span
        className={`absolute -right-0.5 -bottom-0.5 h-2.5 w-2.5 rounded-full border-2 border-card ${
          status === "ready"
            ? "bg-emerald-500"
            : status === "busy"
              ? "bg-amber-400 animate-pulse"
              : status === "oauth_connected"
                ? "bg-sky-500"
                : "bg-muted-foreground/40"
        }`}
      />
    </div>
  );
}

function CopyRow({ label, value, mono = true }: { label: string; value: string; mono?: boolean }) {
  const [copied, setCopied] = useState(false);
  const onCopy = () => {
    void navigator.clipboard.writeText(value);
    setCopied(true);
    toast.success(`${label} copiado`);
    setTimeout(() => setCopied(false), 1400);
  };
  return (
    <div className="space-y-1">
      <div className="text-[11px] font-medium text-muted-foreground">{label}</div>
      <div className="flex items-center gap-1.5 rounded-lg border bg-muted/40 px-2.5 py-1.5">
        <span className={`flex-1 truncate text-xs ${mono ? "font-mono" : ""}`} title={value}>
          {value}
        </span>
        <button
          type="button"
          onClick={onCopy}
          className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-md hover:bg-muted"
          title={`Copiar ${label}`}
        >
          {copied ? <Check className="h-3.5 w-3.5 text-emerald-500" /> : <Copy className="h-3.5 w-3.5" />}
        </button>
      </div>
    </div>
  );
}

export function DotsPage() {
  const [overview, setOverview] = useState<DotsOverview | null>(null);
  const [messages, setMessages] = useState<DotMessage[]>([]);
  const [loading, setLoading] = useState(true);
  const [publicUrlInput, setPublicUrlInput] = useState("");
  const [showTunnelBar, setShowTunnelBar] = useState(false);
  const [tunnelBusy, setTunnelBusy] = useState(false);
  const [showManualOAuth, setShowManualOAuth] = useState(false);
  const [savingConfig, setSavingConfig] = useState(false);
  const [setupSlotKey, setSetupSlotKey] = useState<string | null>(null);
  const [redirectUriDraft, setRedirectUriDraft] = useState("");
  const [target, setTarget] = useState<string>("auto");
  const [prompt, setPrompt] = useState("");
  const [sending, setSending] = useState(false);
  const chatEndRef = useRef<HTMLDivElement | null>(null);

  const loadAll = useCallback(async (silent = false) => {
    try {
      if (!silent) setLoading(true);
      const [ov, msgs] = await Promise.all([
        dotsFetch<DotsOverview>("/api/dots/overview"),
        dotsFetch<{ messages: DotMessage[] }>("/api/dots/messages"),
      ]);
      setOverview(ov);
      setPublicUrlInput((prev) => (prev === "" && ov.config.publicBaseUrl ? ov.config.publicBaseUrl : prev));
      if (!ov.config.publicBaseUrl && !silent) setShowTunnelBar(true);
      setMessages(msgs.messages);
    } catch (err) {
      if (!silent) toast.error(err instanceof Error ? err.message : "Error cargando Dots");
    } finally {
      if (!silent) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadAll(false);
    const interval = setInterval(() => void loadAll(true), 15000);
    return () => clearInterval(interval);
  }, [loadAll]);

  useEffect(() => {
    const es = new EventSource("/api/dots/stream", { withCredentials: true });
    const upsert = (msg: DotMessage) => {
      setMessages((prev) => {
        const idx = prev.findIndex((m) => m.request_id === msg.request_id);
        if (idx === -1) return [...prev, msg];
        const next = [...prev];
        next[idx] = msg;
        return next;
      });
    };
    es.addEventListener("message_created", (e) => {
      try {
        upsert(JSON.parse((e as MessageEvent).data));
        void loadAll(true);
      } catch {}
    });
    es.addEventListener("message_updated", (e) => {
      try {
        upsert(JSON.parse((e as MessageEvent).data));
        void loadAll(true);
      } catch {}
    });
    es.addEventListener("slot_updated", () => void loadAll(true));
    es.addEventListener("messages_cleared", () => setMessages([]));
    return () => es.close();
  }, [loadAll]);

  useEffect(() => {
    chatEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages.length, target]);

  const handleToggleTunnel = async () => {
    setTunnelBusy(true);
    try {
      const running = overview?.tunnel?.running;
      const ov = await dotsFetch<DotsOverview>(running ? "/api/dots/tunnel/stop" : "/api/dots/tunnel/start", {
        method: "POST",
      });
      setOverview(ov);
      if (ov.config.publicBaseUrl) setPublicUrlInput(ov.config.publicBaseUrl);
      toast.success(running ? "Túnel apagado" : `Túnel listo: ${ov.config.publicBaseUrl}`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "No se pudo iniciar el túnel");
    } finally {
      setTunnelBusy(false);
    }
  };

  const handleSavePublicUrl = async () => {
    setSavingConfig(true);
    try {
      const ov = await dotsFetch<DotsOverview>("/api/dots/config", {
        method: "PUT",
        body: JSON.stringify({ publicBaseUrl: publicUrlInput }),
      });
      setOverview(ov);
      setShowTunnelBar(false);
      toast.success("URL pública HTTPS guardada");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "No se pudo guardar");
    } finally {
      setSavingConfig(false);
    }
  };

  const handleOpenSetup = (slot: DotSlot) => {
    setSetupSlotKey(slot.slotKey);
    setRedirectUriDraft(slot.redirectUri || "");
  };

  const handleSaveSlot = async (slotKey: string) => {
    try {
      const ov = await dotsFetch<DotsOverview>(`/api/dots/slots/${slotKey}`, {
        method: "PUT",
        body: JSON.stringify({ redirectUri: redirectUriDraft }),
      });
      setOverview(ov);
      toast.success(`Conector Dot #${slotKey} actualizado`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Error guardando conector");
    }
  };

  const handleDisconnect = async (slotKey: string) => {
    try {
      const ov = await dotsFetch<DotsOverview>(`/api/dots/slots/${slotKey}/disconnect`, { method: "POST" });
      setOverview(ov);
      toast.success(`Dot #${slotKey} desconectado`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Error al desconectar");
    }
  };

  const handleSend = async (e?: React.FormEvent) => {
    e?.preventDefault();
    const text = prompt.trim();
    if (!text || sending) return;
    setSending(true);
    try {
      const res = await dotsFetch<{ messages: DotMessage[] }>("/api/dots/messages", {
        method: "POST",
        body: JSON.stringify({ text, target }),
      });
      setPrompt("");
      setMessages((prev) => {
        const ids = new Set(prev.map((m) => m.request_id));
        return [...prev, ...res.messages.filter((m) => !ids.has(m.request_id))];
      });
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "No se pudo enviar");
    } finally {
      setSending(false);
    }
  };

  const handleCancel = async (requestId: string) => {
    try {
      await dotsFetch(`/api/dots/messages/${requestId}/cancel`, { method: "POST" });
      toast.info("Solicitud cancelada");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Error al cancelar");
    }
  };

  const handleClear = async () => {
    try {
      await dotsFetch("/api/dots/messages", { method: "DELETE" });
      setMessages([]);
      toast.success("Conversación limpiada");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Error limpiando");
    }
  };

  const slots = overview?.slots ?? [];
  const selectedSlot = slots.find((s) => s.slotKey === target) ?? null;
  const activeSetupSlot = slots.find((s) => s.slotKey === setupSlotKey) ?? null;
  const visibleMessages =
    target === "auto" || target === "all" ? messages : messages.filter((m) => m.slot_key === target);

  if (loading && !overview) {
    return (
      <div className="flex h-64 items-center justify-center gap-2 text-sm text-muted-foreground">
        <Loader2 className="h-4 w-4 animate-spin" />
        Cargando tus Dots...
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-4">
      {/* Slim Header Bar */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2.5">
          <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-gradient-to-tr from-primary to-indigo-500 text-primary-foreground shadow-sm">
            <Sparkles className="h-4 w-4" />
          </div>
          <div>
            <div className="flex items-center gap-2">
              <h1 className="text-base font-semibold tracking-tight">Dots Pool</h1>
              <span className="rounded-full border bg-card px-2 py-0.5 text-[11px] font-medium">
                {overview?.summary.readySlots ?? 0}/{overview?.summary.totalSlots ?? 0} bots activos
              </span>
            </div>
            <p className="text-xs text-muted-foreground">
              Tus 3 cuentas y sus bots Dot en una sola pestaña con límites estimados en vivo
            </p>
          </div>
        </div>

        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => void handleToggleTunnel()}
            disabled={tunnelBusy}
            className={`inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-medium transition ${
              overview?.tunnel?.running
                ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-500 hover:bg-emerald-500/20"
                : "bg-primary text-primary-foreground border-transparent hover:opacity-90"
            }`}
          >
            {tunnelBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Zap className="h-3.5 w-3.5" />}
            {overview?.tunnel?.running ? "Túnel activo" : "Encender Túnel (1 clic)"}
          </button>
          <button
            type="button"
            onClick={() => setShowTunnelBar((v) => !v)}
            className="inline-flex items-center gap-1.5 rounded-lg border bg-card px-2.5 py-1.5 text-xs font-medium hover:bg-muted"
            title="Usar URL manual (ngrok / dominio propio)"
          >
            <Link2 className="h-3.5 w-3.5" />
            URL
          </button>
          <button
            type="button"
            onClick={() => void loadAll(false)}
            className="inline-flex h-8 w-8 items-center justify-center rounded-lg border bg-card hover:bg-muted"
            title="Refrescar límites"
          >
            <RefreshCw className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      {/* Collapsible Tunnel URL Bar */}
      {showTunnelBar && (
        <div className="flex flex-wrap items-center gap-2 rounded-xl border border-primary/30 bg-card p-3 shadow-xs">
          <span className="text-xs font-medium text-muted-foreground">URL pública HTTPS (cloudflared / ngrok):</span>
          <input
            type="url"
            value={publicUrlInput}
            onChange={(e) => setPublicUrlInput(e.target.value)}
            placeholder="https://tu-tunel.trycloudflare.com"
            className="min-w-[260px] flex-1 rounded-lg border bg-background px-3 py-1.5 font-mono text-xs outline-none focus:border-primary"
          />
          <button
            type="button"
            onClick={handleSavePublicUrl}
            disabled={savingConfig}
            className="inline-flex items-center gap-1.5 rounded-lg bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground hover:opacity-90 disabled:opacity-50"
          >
            {savingConfig ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Check className="h-3.5 w-3.5" />}
            Guardar
          </button>
        </div>
      )}

      {/* Main Split Workspace: Left = 3 Accounts + Connected Bots | Right = Live Bot Stage */}
      <div className="grid gap-4 lg:grid-cols-[360px_1fr]">
        {/* Left Rail: Pool Modes + 3 Account-Dot Cards */}
        <div className="flex flex-col gap-3">
          {/* Quick Pool Mode Buttons */}
          <div className="grid grid-cols-2 gap-2">
            <button
              type="button"
              onClick={() => setTarget("auto")}
              className={`flex items-center gap-2 rounded-xl border p-2.5 text-left transition ${
                target === "auto"
                  ? "border-primary bg-primary/10 shadow-xs"
                  : "bg-card hover:bg-muted/50"
              }`}
            >
              <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-primary/15 text-primary">
                <Zap className="h-4 w-4" />
              </div>
              <div className="min-w-0">
                <div className="text-xs font-semibold">Auto Pool</div>
                <div className="truncate text-[10px] text-muted-foreground">Mejor cuota libre</div>
              </div>
            </button>

            <button
              type="button"
              onClick={() => setTarget("all")}
              className={`flex items-center gap-2 rounded-xl border p-2.5 text-left transition ${
                target === "all"
                  ? "border-primary bg-primary/10 shadow-xs"
                  : "bg-card hover:bg-muted/50"
              }`}
            >
              <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-violet-500/15 text-violet-500">
                <Layers className="h-4 w-4" />
              </div>
              <div className="min-w-0">
                <div className="text-xs font-semibold">Paralelo ×3</div>
                <div className="truncate text-[10px] text-muted-foreground">Todos a la vez</div>
              </div>
            </button>
          </div>

          {/* Account + Bot Paired Cards */}
          <div className="flex flex-col gap-2.5">
            {slots.map((slot) => {
              const isSelected = target === slot.slotKey;
              const p5 = slot.usage.primaryRemainingPercent;
              const p7 = slot.usage.secondaryRemainingPercent;
              const accent = accentFor(slot.slotKey);
              const statusText =
                slot.connectionStatus === "ready"
                  ? "Bot listo"
                  : slot.connectionStatus === "busy"
                    ? "Respondiendo..."
                    : slot.connectionStatus === "oauth_connected"
                      ? "Falta suscribir"
                      : "Sin conectar";

              return (
                <div
                  key={slot.slotKey}
                  onClick={() => setTarget(slot.slotKey)}
                  className={`cursor-pointer rounded-xl border p-3.5 transition ${
                    isSelected
                      ? "border-primary bg-card ring-1 ring-primary/30 shadow-sm"
                      : "bg-card/80 hover:border-primary/40 hover:bg-card"
                  }`}
                >
                  {/* Top Row: Bot Orb right next to Account identity */}
                  <div className="flex items-center gap-3">
                    <DotOrb slotKey={slot.slotKey} status={slot.connectionStatus} />
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center justify-between gap-1.5">
                        <span className="truncate text-xs font-semibold" title={slot.email}>
                          {slot.email}
                        </span>
                        <span className={`shrink-0 rounded-full border px-2 py-0.5 text-[10px] font-medium ${accent.pill}`}>
                          Dot #{slot.slotKey}
                        </span>
                      </div>
                      <div className="mt-0.5 flex items-center justify-between text-[11px] text-muted-foreground">
                        <span>{statusText}</span>
                        <span className="uppercase">{slot.planType}</span>
                      </div>
                    </div>
                  </div>

                  {/* Live Estimated Limits Bars */}
                  <div className="mt-3 grid grid-cols-2 gap-2.5 rounded-lg bg-muted/40 p-2">
                    <div className="space-y-1">
                      <div className="flex items-center justify-between text-[10px]">
                        <span className="text-muted-foreground">5h</span>
                        <span className="font-mono font-semibold">
                          {p5 !== null ? `${Math.round(p5)}%` : "—"}
                          <span className="ml-1 font-normal text-muted-foreground">{formatReset(slot.resetAtPrimary)}</span>
                        </span>
                      </div>
                      <div className="h-1.5 overflow-hidden rounded-full bg-muted">
                        <div className={`h-full rounded-full ${pctBarColor(p5)}`} style={{ width: `${Math.max(0, Math.min(100, p5 ?? 0))}%` }} />
                      </div>
                    </div>

                    <div className="space-y-1">
                      <div className="flex items-center justify-between text-[10px]">
                        <span className="text-muted-foreground">7d</span>
                        <span className="font-mono font-semibold">
                          {p7 !== null ? `${Math.round(p7)}%` : "—"}
                          <span className="ml-1 font-normal text-muted-foreground">{formatReset(slot.resetAtSecondary)}</span>
                        </span>
                      </div>
                      <div className="h-1.5 overflow-hidden rounded-full bg-muted">
                        <div className={`h-full rounded-full ${pctBarColor(p7)}`} style={{ width: `${Math.max(0, Math.min(100, p7 ?? 0))}%` }} />
                      </div>
                    </div>
                  </div>

                  {/* Connector Action Row */}
                  <div className="mt-2.5 flex items-center gap-1.5" onClick={(e) => e.stopPropagation()}>
                    <button
                      type="button"
                      onClick={() => handleOpenSetup(slot)}
                      className="inline-flex flex-1 items-center justify-center gap-1.5 rounded-lg border bg-background px-2.5 py-1 text-[11px] font-medium hover:bg-muted"
                    >
                      <Settings2 className="h-3 w-3" />
                      {slot.subscribed ? "Ver Conector" : "Conectar Bot"}
                    </button>
                    {(slot.oauthConnected || slot.subscribed) && (
                      <button
                        type="button"
                        onClick={() => void handleDisconnect(slot.slotKey)}
                        className="inline-flex items-center justify-center rounded-lg border border-rose-500/30 px-2 py-1 text-rose-500 hover:bg-rose-500/10"
                        title="Desconectar"
                      >
                        <Unplug className="h-3 w-3" />
                      </button>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        </div>

        {/* Right Stage: Live Bot Reflection & Unified Chat */}
        <div className="flex min-h-[540px] flex-col overflow-hidden rounded-2xl border bg-card shadow-xs">
          {/* Bot Stage Header */}
          <div className="flex items-center justify-between gap-3 border-b bg-muted/20 px-4 py-3">
            <div className="flex items-center gap-3">
              {selectedSlot ? (
                <>
                  <DotOrb slotKey={selectedSlot.slotKey} status={selectedSlot.connectionStatus} size="lg" />
                  <div>
                    <div className="flex items-center gap-2">
                      <span className="text-sm font-semibold">Dot #{selectedSlot.slotKey}</span>
                      <span className="text-xs text-muted-foreground">· {selectedSlot.email}</span>
                    </div>
                    <div className="text-[11px] text-muted-foreground">
                      Cuota estimada: 5h {selectedSlot.usage.primaryRemainingPercent ?? "—"}% · 7d{" "}
                      {selectedSlot.usage.secondaryRemainingPercent ?? "—"}%
                    </div>
                  </div>
                </>
              ) : (
                <>
                  <div className="flex -space-x-2">
                    {slots.slice(0, 3).map((s) => (
                      <DotOrb key={s.slotKey} slotKey={s.slotKey} status={s.connectionStatus} size="sm" />
                    ))}
                  </div>
                  <div>
                    <div className="text-sm font-semibold">
                      {target === "all" ? "Los 3 Dots en Paralelo" : "Auto Pool (Balanceo por cuota)"}
                    </div>
                    <div className="text-[11px] text-muted-foreground">
                      {target === "all"
                        ? "Cada mensaje se envía simultáneamente a todos los bots conectados"
                        : "Enruta automáticamente al Dot libre con mayor cuota estimada"}
                    </div>
                  </div>
                </>
              )}
            </div>

            <button
              type="button"
              onClick={() => void handleClear()}
              className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-xs text-muted-foreground hover:bg-muted hover:text-foreground"
            >
              <Trash2 className="h-3.5 w-3.5" />
              Limpiar
            </button>
          </div>

          {/* Messages / Bot Conversation Feed */}
          <div className="flex flex-1 flex-col gap-4 overflow-y-auto p-4">
            {visibleMessages.length === 0 ? (
              <div className="my-auto flex flex-col items-center justify-center gap-3 py-10 text-center">
                {selectedSlot ? (
                  <DotOrb slotKey={selectedSlot.slotKey} status={selectedSlot.connectionStatus} size="lg" />
                ) : (
                  <div className="flex h-12 w-12 items-center justify-center rounded-2xl bg-primary/10 text-primary">
                    <Bot className="h-6 w-6" />
                  </div>
                )}
                <div className="space-y-1">
                  <h3 className="text-sm font-semibold">
                    {selectedSlot
                      ? selectedSlot.subscribed
                        ? `Dot #${selectedSlot.slotKey} listo para trabajar`
                        : `Conecta el Dot de ${selectedSlot.email}`
                      : (overview?.summary.readySlots ?? 0) > 0
                        ? "Pool Multi-Dot listo"
                        : "Conecta tus 3 Dots en 1 minuto"}
                  </h3>
                  <p className="max-w-md text-xs text-muted-foreground">
                    {selectedSlot && !selectedSlot.subscribed
                      ? "Abre el asistente de conector de esta cuenta, pégalo en chatgpt.com/plugins y tu bot aparecerá vivo aquí al instante."
                      : "Escribe abajo para enviar una tarea. Verás el progreso paso a paso y la respuesta final reflejada en vivo con la cuenta que respondió."}
                  </p>
                </div>
                {selectedSlot && !selectedSlot.subscribed && (
                  <button
                    type="button"
                    onClick={() => handleOpenSetup(selectedSlot)}
                    className="inline-flex items-center gap-1.5 rounded-lg bg-primary px-3.5 py-2 text-xs font-medium text-primary-foreground hover:opacity-90"
                  >
                    <PlugZap className="h-3.5 w-3.5" />
                    Configurar Conector Dot #{selectedSlot.slotKey}
                  </button>
                )}
              </div>
            ) : (
              visibleMessages.map((m) => {
                const slotMeta = slots.find((s) => s.slotKey === m.slot_key);
                const accent = accentFor(m.slot_key);
                const active = m.status === "pending" || m.status === "in_progress";
                return (
                  <div key={m.request_id} className="space-y-2.5">
                    {/* User Bubble */}
                    {m.prompt_text && (
                      <div className="flex justify-end">
                        <div className="max-w-[82%] rounded-2xl rounded-tr-sm bg-primary px-3.5 py-2.5 text-sm text-primary-foreground shadow-xs whitespace-pre-wrap">
                          {m.prompt_text}
                        </div>
                      </div>
                    )}

                    {/* Bot Bubble */}
                    <div className="flex items-start gap-2.5">
                      <DotOrb
                        slotKey={m.slot_key}
                        status={active ? "busy" : slotMeta?.connectionStatus ?? "ready"}
                        size="sm"
                      />
                      <div className="min-w-0 max-w-[86%] flex-1 space-y-2 rounded-2xl rounded-tl-sm border bg-muted/30 px-3.5 py-2.5">
                        <div className="flex items-center justify-between gap-2 text-[11px]">
                          <div className="flex items-center gap-1.5">
                            <span className={`rounded-full border px-1.5 py-0.2 font-semibold ${accent.pill}`}>
                              Dot #{m.slot_key}
                            </span>
                            <span className="truncate text-muted-foreground">{m.account_email}</span>
                            {m.direction === "push" && (
                              <span className="rounded bg-sky-500/15 px-1.5 text-[10px] text-sky-500">Push</span>
                            )}
                          </div>
                          {active && (
                            <button
                              type="button"
                              onClick={() => void handleCancel(m.request_id)}
                              className="rounded border px-1.5 py-0.5 text-[10px] text-muted-foreground hover:bg-muted"
                            >
                              Cancelar
                            </button>
                          )}
                        </div>

                        {m.progress.length > 0 && (
                          <div className="space-y-1 rounded-lg bg-background/60 px-2.5 py-1.5 text-[11px] text-muted-foreground">
                            {m.progress.map((p, idx) => (
                              <div key={p.idempotency_key || idx} className="flex items-start gap-1.5">
                                <span className={`mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full ${accent.dot}`} />
                                <span>{p.text}</span>
                              </div>
                            ))}
                          </div>
                        )}

                        {m.reply_text && (
                          <div className="text-sm leading-relaxed whitespace-pre-wrap">{m.reply_text}</div>
                        )}

                        {m.error_message && (
                          <div className="rounded-lg bg-rose-500/10 px-2.5 py-1.5 text-xs text-rose-500">
                            {m.error_message}
                          </div>
                        )}

                        {active && !m.reply_text && (
                          <div className="flex items-center gap-1.5 text-xs text-muted-foreground">
                            <Loader2 className="h-3.5 w-3.5 animate-spin" />
                            Dot #{m.slot_key} está pensando...
                          </div>
                        )}
                      </div>
                    </div>
                  </div>
                );
              })
            )}
            <div ref={chatEndRef} />
          </div>

          {/* Composer */}
          <form onSubmit={handleSend} className="flex items-center gap-2 border-t bg-muted/15 p-3">
            <input
              type="text"
              value={prompt}
              onChange={(e) => setPrompt(e.target.value)}
              placeholder={
                target === "auto"
                  ? "Escribe al Pool Auto (elige el Dot con más cuota libre)..."
                  : target === "all"
                    ? "Escribe a los 3 Dots en paralelo..."
                    : `Escribe directo a Dot #${target} (${selectedSlot?.email ?? ""})...`
              }
              className="flex-1 rounded-xl border bg-background px-3.5 py-2.5 text-sm outline-none focus:border-primary"
            />
            <button
              type="submit"
              disabled={sending || !prompt.trim()}
              className="inline-flex items-center gap-1.5 rounded-xl bg-primary px-4 py-2.5 text-sm font-medium text-primary-foreground hover:opacity-90 disabled:opacity-50"
            >
              {sending ? <Loader2 className="h-4 w-4 animate-spin" /> : <Send className="h-4 w-4" />}
              Enviar
            </button>
          </form>
        </div>
      </div>

      {/* Clean Connector Setup Modal */}
      {activeSetupSlot && overview && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4 backdrop-blur-xs">
          <div className="w-full max-w-2xl rounded-2xl border bg-card p-5 shadow-xl">
            <div className="mb-4 flex items-center justify-between gap-2">
              <div className="flex items-center gap-2.5">
                <DotOrb slotKey={activeSetupSlot.slotKey} status={activeSetupSlot.connectionStatus} />
                <div>
                  <h2 className="text-sm font-semibold">
                    Conectar Dot #{activeSetupSlot.slotKey} ({activeSetupSlot.email})
                  </h2>
                  <p className="text-xs text-muted-foreground">
                    Copia estos datos en tu cuenta de ChatGPT → Plugins MCP
                  </p>
                </div>
              </div>
              <div className="flex items-center gap-2">
                <a
                  href="https://chatgpt.com/plugins"
                  target="_blank"
                  rel="noreferrer"
                  className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-xs font-medium hover:bg-muted"
                >
                  chatgpt.com/plugins
                  <ExternalLink className="h-3 w-3" />
                </a>
                <button
                  type="button"
                  onClick={() => setSetupSlotKey(null)}
                  className="rounded-lg p-1.5 hover:bg-muted"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
            </div>

            {!overview.config.publicBaseUrl && (
              <div className="mb-4 flex items-center justify-between gap-3 rounded-xl border border-amber-500/30 bg-amber-500/10 p-3">
                <span className="text-xs text-amber-500">
                  Primero enciende el túnel HTTPS automático con 1 clic para generar la URL de este Dot.
                </span>
                <button
                  type="button"
                  onClick={() => void handleToggleTunnel()}
                  disabled={tunnelBusy}
                  className="inline-flex shrink-0 items-center gap-1.5 rounded-lg bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground"
                >
                  {tunnelBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Zap className="h-3.5 w-3.5" />}
                  Encender Túnel
                </button>
              </div>
            )}

            <div className="space-y-3">
              <CopyRow
                label="Paso 1 — Pega esta única URL en chatgpt.com/plugins (OAuth automático, solo dale Aprobar)"
                value={activeSetupSlot.mcpUrl}
              />
              <CopyRow
                label="Paso 2 — Pega esta frase 1 vez en el chat de tu Dot para activarlo aquí"
                value={activeSetupSlot.subscribePrompt}
                mono={false}
              />

              <button
                type="button"
                onClick={() => setShowManualOAuth((v) => !v)}
                className="text-[11px] font-medium text-muted-foreground underline-offset-2 hover:underline"
              >
                {showManualOAuth ? "Ocultar campos OAuth manuales" : "Mostrar campos OAuth manuales (solo si ChatGPT los pide)"}
              </button>

              {showManualOAuth && (
                <div className="space-y-3 rounded-xl border bg-muted/20 p-3">
                  <div className="grid gap-2.5 sm:grid-cols-2">
                    <CopyRow label="Client ID (auth=none, sin secret)" value={activeSetupSlot.clientId} />
                    <CopyRow label="Scopes" value={activeSetupSlot.scopes} />
                    <CopyRow label="Authorization URL" value={activeSetupSlot.authorizeUrl} />
                    <CopyRow label="Token URL" value={activeSetupSlot.tokenUrl} />
                  </div>
                  <div className="flex gap-2">
                    <input
                      type="url"
                      value={redirectUriDraft}
                      onChange={(e) => setRedirectUriDraft(e.target.value)}
                      placeholder="Callback URI (opcional, se auto-captura)"
                      className="flex-1 rounded-lg border bg-background px-2.5 py-1.5 font-mono text-xs outline-none"
                    />
                    <button
                      type="button"
                      onClick={() => void handleSaveSlot(activeSetupSlot.slotKey)}
                      className="rounded-lg bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground hover:opacity-90"
                    >
                      Guardar
                    </button>
                  </div>
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
