import { useCallback, useEffect, useRef, useState } from "react";
import {
  ArrowUp,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  ExternalLink,
  Layers,
  Link2,
  Loader2,
  PanelLeft,
  PlugZap,
  RefreshCw,
  Settings2,
  Sparkles,
  Square,
  SquarePen,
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

function shortEmail(email: string): string {
  const at = email.indexOf("@");
  return at > 0 ? email.slice(0, at) : email;
}

function pctBarTone(pct: number | null): string {
  if (pct === null) return "bg-foreground/20";
  if (pct >= 50) return "bg-emerald-500";
  if (pct >= 20) return "bg-amber-500";
  return "bg-rose-500";
}

/** Minimalist OpenAI-style breathing Dot emblem */
function OpenAIDotEmblem({
  status,
  size = "md",
}: {
  status: DotSlot["connectionStatus"] | "pool";
  size?: "xs" | "sm" | "md" | "lg";
}) {
  const dims =
    size === "lg"
      ? "h-11 w-11"
      : size === "md"
        ? "h-7 w-7"
        : size === "sm"
          ? "h-6 w-6"
          : "h-4 w-4";
  const inner =
    size === "lg"
      ? "h-4 w-4"
      : size === "md"
        ? "h-2.5 w-2.5"
        : size === "sm"
          ? "h-2 w-2"
          : "h-1.5 w-1.5";

  const isBusy = status === "busy";
  const isReady = status === "ready" || status === "pool";
  const isOAuth = status === "oauth_connected";

  return (
    <span
      className={`relative inline-flex shrink-0 items-center justify-center rounded-full border transition-all ${dims} ${
        isReady || isBusy
          ? "border-foreground/15 bg-foreground text-background shadow-xs"
          : isOAuth
            ? "border-sky-500/40 bg-sky-500/10 text-sky-500"
            : "border-border bg-muted/60 text-muted-foreground"
      }`}
    >
      {isBusy && (
        <span className="absolute inset-0 animate-ping rounded-full bg-foreground/25" />
      )}
      <span
        className={`rounded-full ${inner} ${
          isBusy
            ? "bg-emerald-400 animate-pulse"
            : isReady
              ? "bg-background"
              : isOAuth
                ? "bg-sky-500"
                : "bg-muted-foreground/45"
        }`}
      />
      {(isReady || isBusy) && size !== "xs" && (
        <span
          className={`absolute -right-0.5 -bottom-0.5 h-2 w-2 rounded-full border border-background ${
            isBusy ? "bg-amber-400" : "bg-emerald-500"
          }`}
        />
      )}
    </span>
  );
}

function CopyLine({ label, value, mono = true }: { label: string; value: string; mono?: boolean }) {
  const [copied, setCopied] = useState(false);
  const copy = () => {
    void navigator.clipboard.writeText(value);
    setCopied(true);
    toast.success("Copiado al portapapeles");
    setTimeout(() => setCopied(false), 1400);
  };
  return (
    <div className="space-y-1.5">
      <div className="text-xs font-medium text-muted-foreground">{label}</div>
      <div className="flex items-center gap-2 rounded-xl border border-border/80 bg-muted/40 px-3 py-2">
        <span className={`flex-1 truncate text-xs ${mono ? "font-mono" : ""}`} title={value}>
          {value}
        </span>
        <button
          type="button"
          onClick={copy}
          title={`Copiar ${label}`}
          aria-label={`Copiar ${label}`}
          className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-lg text-muted-foreground hover:bg-muted hover:text-foreground"
        >
          {copied ? <Check className="h-3.5 w-3.5 text-emerald-500" /> : <Copy className="h-3.5 w-3.5" />}
        </button>
      </div>
    </div>
  );
}

function ThinkingAccordion({
  progress,
  active,
}: {
  progress: DotProgress[];
  active: boolean;
}) {
  const [open, setOpen] = useState(active);
  if (progress.length === 0 && !active) return null;

  return (
    <div className="mb-2">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="inline-flex items-center gap-1.5 text-xs font-medium text-muted-foreground transition hover:text-foreground"
      >
        {active ? (
          <Loader2 className="h-3.5 w-3.5 animate-spin" />
        ) : open ? (
          <ChevronDown className="h-3.5 w-3.5" />
        ) : (
          <ChevronRight className="h-3.5 w-3.5" />
        )}
        <span>
          {active
            ? progress.length > 0
              ? progress[progress.length - 1].text
              : "Pensando..."
            : `Razonó en ${progress.length} ${progress.length === 1 ? "paso" : "pasos"}`}
        </span>
      </button>
      {open && progress.length > 0 && (
        <div className="mt-2 space-y-1.5 border-l border-border pl-3 text-xs text-muted-foreground">
          {progress.map((p, idx) => (
            <div key={p.idempotency_key || idx} className="leading-relaxed">
              {p.text}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

export function DotsPage() {
  const [overview, setOverview] = useState<DotsOverview | null>(null);
  const [messages, setMessages] = useState<DotMessage[]>([]);
  const [loading, setLoading] = useState(true);
  const [sidebarOpen, setSidebarOpen] = useState(true);
  const [publicUrlInput, setPublicUrlInput] = useState("");
  const [showUrlEdit, setShowUrlEdit] = useState(false);
  const [tunnelBusy, setTunnelBusy] = useState(false);
  const [showManualOAuth, setShowManualOAuth] = useState(false);
  const [savingConfig, setSavingConfig] = useState(false);
  const [setupSlotKey, setSetupSlotKey] = useState<string | null>(null);
  const [redirectUriDraft, setRedirectUriDraft] = useState("");
  const [target, setTarget] = useState<string>("auto");
  const [prompt, setPrompt] = useState("");
  const [sending, setSending] = useState(false);
  const chatEndRef = useRef<HTMLDivElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);

  const fetchAll = useCallback(async () => {
    const [ov, msgs] = await Promise.all([
      dotsFetch<DotsOverview>("/api/dots/overview"),
      dotsFetch<{ messages: DotMessage[] }>("/api/dots/messages"),
    ]);
    setOverview(ov);
    setPublicUrlInput((prev) => (prev === "" && ov.config.publicBaseUrl ? ov.config.publicBaseUrl : prev));
    setMessages(msgs.messages);
  }, []);

  const loadAll = useCallback(
    async (silent = false) => {
      try {
        if (!silent) setLoading(true);
        await fetchAll();
      } catch (err) {
        if (!silent) toast.error(err instanceof Error ? err.message : "Error cargando Dots");
      } finally {
        if (!silent) setLoading(false);
      }
    },
    [fetchAll],
  );

  useEffect(() => {
    let active = true;
    const syncInitial = async () => {
      try {
        const [ov, msgs] = await Promise.all([
          dotsFetch<DotsOverview>("/api/dots/overview"),
          dotsFetch<{ messages: DotMessage[] }>("/api/dots/messages"),
        ]);
        if (!active) return;
        setOverview(ov);
        setPublicUrlInput((prev) => (prev === "" && ov.config.publicBaseUrl ? ov.config.publicBaseUrl : prev));
        setMessages(msgs.messages);
      } catch {
        // initial poll fails silently; explicit reload surfaces errors
      } finally {
        if (active) setLoading(false);
      }
    };
    const interval = setInterval(() => {
      void syncInitial();
    }, 15000);
    const bootstrapTimer = setTimeout(() => {
      void syncInitial();
    }, 0);
    return () => {
      active = false;
      clearTimeout(bootstrapTimer);
      clearInterval(interval);
    };
  }, []);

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
      } catch {
        /* ignore malformed SSE payload */
      }
    });
    es.addEventListener("message_updated", (e) => {
      try {
        upsert(JSON.parse((e as MessageEvent).data));
        void loadAll(true);
      } catch {
        /* ignore malformed SSE payload */
      }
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
      toast.success(running ? "Túnel detenido" : "Túnel HTTPS listo");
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
      setShowUrlEdit(false);
      toast.success("URL guardada");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Error guardando URL");
    } finally {
      setSavingConfig(false);
    }
  };

  const handleOpenSetup = (slot: DotSlot) => {
    setSetupSlotKey(slot.slotKey);
    setRedirectUriDraft(slot.redirectUri || "");
    setShowManualOAuth(false);
  };

  const handleSaveSlot = async (slotKey: string) => {
    try {
      const ov = await dotsFetch<DotsOverview>(`/api/dots/slots/${slotKey}`, {
        method: "PUT",
        body: JSON.stringify({ redirectUri: redirectUriDraft }),
      });
      setOverview(ov);
      toast.success(`Dot #${slotKey} actualizado`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Error guardando");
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

  const handleSend = async (customText?: string) => {
    const text = (customText ?? prompt).trim();
    if (!text || sending) return;
    setSending(true);
    try {
      const res = await dotsFetch<{ messages: DotMessage[] }>("/api/dots/messages", {
        method: "POST",
        body: JSON.stringify({ text, target }),
      });
      if (!customText) {
        setPrompt("");
        if (textareaRef.current) textareaRef.current.style.height = "auto";
      }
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
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Error cancelando");
    }
  };

  const handleClear = async () => {
    if (!window.confirm("¿Limpiar todo el historial de mensajes de todos los Dots?")) return;
    try {
      await dotsFetch("/api/dots/messages", { method: "DELETE" });
      setMessages([]);
      toast.success("Historial limpiado");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Error limpiando");
    }
  };

  const slots = overview?.slots ?? [];
  const selectedSlot = slots.find((s) => s.slotKey === target) ?? null;
  const activeSetupSlot = slots.find((s) => s.slotKey === setupSlotKey) ?? null;
  const visibleMessages =
    target === "auto" || target === "all" ? messages : messages.filter((m) => m.slot_key === target);
  const activeRequests = visibleMessages.filter((m) => m.status === "pending" || m.status === "in_progress");
  const activeRequest = activeRequests[activeRequests.length - 1];

  const renderComposer = (centered: boolean) => (
    <div className={`w-full ${centered ? "max-w-2xl" : "mx-auto max-w-3xl"}`}>
      <div className="rounded-[26px] border border-border/80 bg-muted/45 px-4 pt-3 pb-2.5 shadow-sm transition focus-within:border-foreground/25 focus-within:bg-muted/60">
        <textarea
          ref={textareaRef}
          rows={1}
          value={prompt}
          onChange={(e) => {
            setPrompt(e.target.value);
            e.target.style.height = "auto";
            e.target.style.height = `${Math.min(e.target.scrollHeight, 180)}px`;
          }}
          onKeyDown={(e) => {
            if (e.nativeEvent.isComposing) return;
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              void handleSend();
            }
          }}
          placeholder={
            target === "auto"
              ? "Pregunta cualquier cosa (Auto elige el Dot con más cuota)..."
              : target === "all"
                ? "Envía una tarea a los 3 Dots a la vez..."
                : `Escribe a Dot #${target} (${shortEmail(selectedSlot?.email ?? "")})...`
          }
          className="max-h-44 w-full resize-none bg-transparent text-[15px] leading-6 outline-none placeholder:text-muted-foreground/75"
        />

        <div className="mt-2 flex items-center justify-between gap-2">
          {/* Compact OpenAI-style inline target pills */}
          <div className="flex flex-wrap items-center gap-1">
            <button
              type="button"
              onClick={() => setTarget("auto")}
              className={`inline-flex items-center gap-1 rounded-full px-2.5 py-1 text-xs font-medium transition ${
                target === "auto"
                  ? "bg-foreground text-background"
                  : "text-muted-foreground hover:bg-muted hover:text-foreground"
              }`}
            >
              <Zap className="h-3 w-3" />
              Auto
            </button>
            {slots.map((s) => (
              <button
                key={s.slotKey}
                type="button"
                onClick={() => setTarget(s.slotKey)}
                className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-xs font-medium transition ${
                  target === s.slotKey
                    ? "bg-foreground text-background"
                    : "text-muted-foreground hover:bg-muted hover:text-foreground"
                }`}
              >
                <span
                  className={`h-1.5 w-1.5 rounded-full ${
                    s.subscribed ? "bg-emerald-500" : "bg-muted-foreground/40"
                  }`}
                />
                Dot {s.slotKey}
              </button>
            ))}
            <button
              type="button"
              onClick={() => setTarget("all")}
              className={`inline-flex items-center gap-1 rounded-full px-2.5 py-1 text-xs font-medium transition ${
                target === "all"
                  ? "bg-foreground text-background"
                  : "text-muted-foreground hover:bg-muted hover:text-foreground"
              }`}
            >
              <Layers className="h-3 w-3" />
              ×3
            </button>
          </div>

          {/* OpenAI circular Send / Stop button */}
          {activeRequest && !prompt.trim() ? (
            <button
              type="button"
              onClick={() => void handleCancel(activeRequest.request_id)}
              className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-foreground text-background transition hover:opacity-85"
              title="Detener"
            >
              <Square className="h-3.5 w-3.5 fill-current" />
            </button>
          ) : (
            <button
              type="button"
              onClick={() => void handleSend()}
              disabled={sending || !prompt.trim()}
              className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-foreground text-background transition hover:opacity-85 disabled:opacity-25"
              title="Enviar"
            >
              {sending ? <Loader2 className="h-4 w-4 animate-spin" /> : <ArrowUp className="h-4 w-4 stroke-[2.4]" />}
            </button>
          )}
        </div>
      </div>
    </div>
  );

  if (loading && !overview) {
    return (
      <div className="flex h-[72vh] items-center justify-center gap-2 text-sm text-muted-foreground">
        <Loader2 className="h-4 w-4 animate-spin" />
        Cargando Dots...
      </div>
    );
  }

  return (
    <div className="-mt-4 flex h-[calc(100dvh-132px)] min-h-[580px] overflow-hidden rounded-2xl border border-border/70 bg-background shadow-xs">
      {/* Left OpenAI Sidebar */}
      {sidebarOpen && (
        <aside className="flex w-full max-w-[272px] shrink-0 flex-col border-r border-border/70 bg-muted/20 sm:w-[272px]">
          {/* Sidebar Header */}
          <div className="flex items-center justify-between px-3 py-3">
            <button
              type="button"
              onClick={() => setSidebarOpen(false)}
              className="inline-flex h-8 w-8 items-center justify-center rounded-lg text-muted-foreground hover:bg-muted hover:text-foreground"
              title="Ocultar barra lateral"
            >
              <PanelLeft className="h-4 w-4" />
            </button>
            <button
              type="button"
              onClick={() => void handleClear()}
              className="inline-flex h-8 items-center gap-1.5 rounded-lg px-2.5 text-xs font-medium text-muted-foreground hover:bg-muted hover:text-foreground"
              title="Limpiar todo el historial"
            >
              <SquarePen className="h-3.5 w-3.5" />
              Limpiar
            </button>
          </div>

          {/* Pool Views */}
          <div className="space-y-0.5 px-2">
            <button
              type="button"
              onClick={() => setTarget("auto")}
              className={`flex w-full items-center gap-2.5 rounded-lg px-2.5 py-2 text-left text-xs font-medium transition ${
                target === "auto" ? "bg-muted text-foreground" : "text-muted-foreground hover:bg-muted/60 hover:text-foreground"
              }`}
            >
              <Zap className="h-3.5 w-3.5 shrink-0" />
              <span className="flex-1 truncate">Auto Pool</span>
              <span className="font-mono text-[10px] opacity-70">
                {overview?.summary.readySlots ?? 0}/{overview?.summary.totalSlots ?? 0}
              </span>
            </button>
            <button
              type="button"
              onClick={() => setTarget("all")}
              className={`flex w-full items-center gap-2.5 rounded-lg px-2.5 py-2 text-left text-xs font-medium transition ${
                target === "all" ? "bg-muted text-foreground" : "text-muted-foreground hover:bg-muted/60 hover:text-foreground"
              }`}
            >
              <Layers className="h-3.5 w-3.5 shrink-0" />
              <span className="flex-1 truncate">Paralelo ×3</span>
              <span className="text-[10px] opacity-70">Todos</span>
            </button>
          </div>

          {/* Section: Connected Accounts & Bots */}
          <div className="mt-4 flex-1 overflow-y-auto px-2">
            <div className="px-2.5 pb-1.5 text-[11px] font-medium text-muted-foreground/80">
              Tus Dots ({slots.length} cuentas)
            </div>
            <div className="space-y-1">
              {slots.map((slot) => {
                const active = target === slot.slotKey;
                const p5 = slot.usage.primaryRemainingPercent;
                const p7 = slot.usage.secondaryRemainingPercent;
                return (
                  <div
                    key={slot.slotKey}
                    onClick={() => setTarget(slot.slotKey)}
                    className={`group cursor-pointer rounded-xl px-2.5 py-2.5 transition ${
                      active ? "bg-muted/90 text-foreground" : "hover:bg-muted/50"
                    }`}
                  >
                    <div className="flex items-center gap-2.5">
                      <OpenAIDotEmblem status={slot.connectionStatus} size="sm" />
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center justify-between gap-1">
                          <span className="truncate text-xs font-medium" title={slot.email}>
                            {shortEmail(slot.email)}
                          </span>
                          <button
                            type="button"
                            onClick={(e) => {
                              e.stopPropagation();
                              handleOpenSetup(slot);
                            }}
                            className="inline-flex h-6 items-center gap-1 rounded-md px-1.5 text-[10px] font-medium text-muted-foreground opacity-80 hover:bg-background hover:text-foreground group-hover:opacity-100"
                            title="Conectar Dot"
                          >
                            {slot.subscribed ? (
                              <Settings2 className="h-3 w-3" />
                            ) : (
                              <>
                                <PlugZap className="h-3 w-3" />
                                <span>Conectar</span>
                              </>
                            )}
                          </button>
                        </div>
                        <div className="mt-0.5 flex items-center justify-between text-[10px] text-muted-foreground">
                          <span>
                            Dot #{slot.slotKey} ·{" "}
                            {slot.connectionStatus === "ready"
                              ? "Listo"
                              : slot.connectionStatus === "busy"
                                ? "Pensando"
                                : slot.connectionStatus === "oauth_connected"
                                  ? "Falta activar"
                                  : "Offline"}
                          </span>
                          <span className="font-mono">
                            {p5 !== null ? `${Math.round(p5)}%` : "—"} · {p7 !== null ? `${Math.round(p7)}%` : "—"}
                          </span>
                        </div>
                      </div>
                    </div>

                    {/* Ultra-thin 2px OpenAI-style quota hairlines */}
                    <div className="mt-2 grid grid-cols-2 gap-1.5">
                      <div className="space-y-0.5">
                        <div className="h-[3px] overflow-hidden rounded-full bg-foreground/10">
                          <div
                            className={`h-full rounded-full ${pctBarTone(p5)}`}
                            style={{ width: `${Math.max(0, Math.min(100, p5 ?? 0))}%` }}
                          />
                        </div>
                        <div className="flex justify-between text-[9px] text-muted-foreground/80">
                          <span>5h</span>
                          <span>{formatReset(slot.resetAtPrimary)}</span>
                        </div>
                      </div>
                      <div className="space-y-0.5">
                        <div className="h-[3px] overflow-hidden rounded-full bg-foreground/10">
                          <div
                            className={`h-full rounded-full ${pctBarTone(p7)}`}
                            style={{ width: `${Math.max(0, Math.min(100, p7 ?? 0))}%` }}
                          />
                        </div>
                        <div className="flex justify-between text-[9px] text-muted-foreground/80">
                          <span>7d</span>
                          <span>{formatReset(slot.resetAtSecondary)}</span>
                        </div>
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          </div>

          {/* Sidebar Footer: 1-Click Tunnel Status */}
          <div className="border-t border-border/70 p-2.5">
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                onClick={() => void handleToggleTunnel()}
                disabled={tunnelBusy}
                className="flex flex-1 items-center gap-2 rounded-lg px-2.5 py-2 text-left text-xs font-medium transition hover:bg-muted"
              >
                {tunnelBusy ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" />
                ) : (
                  <span
                    className={`h-2 w-2 shrink-0 rounded-full ${
                      overview?.tunnel?.running ? "bg-emerald-500" : "bg-muted-foreground/40"
                    }`}
                  />
                )}
                <span className="flex-1 truncate">
                  {overview?.tunnel?.running ? "Túnel HTTPS activo" : "Encender Túnel"}
                </span>
              </button>
              <button
                type="button"
                onClick={() => setShowUrlEdit((v) => !v)}
                className="inline-flex h-8 w-8 items-center justify-center rounded-lg text-muted-foreground hover:bg-muted hover:text-foreground"
                title="URL manual"
              >
                <Link2 className="h-3.5 w-3.5" />
              </button>
            </div>
            {showUrlEdit && (
              <div className="mt-2 flex gap-1.5">
                <input
                  type="url"
                  value={publicUrlInput}
                  onChange={(e) => setPublicUrlInput(e.target.value)}
                  placeholder="https://..."
                  className="min-w-0 flex-1 rounded-lg border bg-background px-2 py-1 font-mono text-[11px] outline-none"
                />
                <button
                  type="button"
                  onClick={() => void handleSavePublicUrl()}
                  disabled={savingConfig}
                  className="rounded-lg bg-foreground px-2.5 py-1 text-[11px] font-medium text-background"
                >
                  OK
                </button>
              </div>
            )}
          </div>
        </aside>
      )}

      {/* Right Main OpenAI Chat Canvas */}
      <div className="flex min-w-0 flex-1 flex-col bg-background">
        {/* Minimal OpenAI Top Bar */}
        <header className="flex h-12 shrink-0 items-center justify-between px-4">
          <div className="flex items-center gap-2">
            {!sidebarOpen && (
              <button
                type="button"
                onClick={() => setSidebarOpen(true)}
                className="inline-flex h-8 w-8 items-center justify-center rounded-lg text-muted-foreground hover:bg-muted hover:text-foreground"
                title="Mostrar barra lateral"
              >
                <PanelLeft className="h-4 w-4" />
              </button>
            )}
            <div className="inline-flex items-center gap-2 rounded-xl px-2.5 py-1.5 text-sm font-semibold">
              <span>
                {selectedSlot
                  ? `Dot #${selectedSlot.slotKey}`
                  : target === "all"
                    ? "Dots ×3"
                    : "Dots"}
              </span>
              <span className="font-normal text-muted-foreground">
                {selectedSlot
                  ? shortEmail(selectedSlot.email)
                  : target === "all"
                    ? "Paralelo"
                    : "Auto"}
              </span>
            </div>
            {selectedSlot && (
              <span className="hidden rounded-full border border-border/70 px-2.5 py-0.5 font-mono text-[11px] text-muted-foreground sm:inline-flex">
                5h {selectedSlot.usage.primaryRemainingPercent ?? "—"}% · 7d{" "}
                {selectedSlot.usage.secondaryRemainingPercent ?? "—"}%
              </span>
            )}
          </div>

          <div className="flex items-center gap-1">
            <button
              type="button"
              onClick={() => {
                const shell = (window as unknown as { dotsShell?: { setLayout?: (m: string) => Promise<unknown> } }).dotsShell;
                if (shell?.setLayout) {
                  void shell.setLayout("split");
                } else {
                  toast.info("Abre Abrir-3-Dots.cmd en tu carpeta codex-lb para ver las 3 cuentas reales de chatgpt.com a la vez.");
                }
              }}
              className="inline-flex items-center gap-1.5 rounded-full border border-border/80 bg-muted/40 px-3 py-1 text-xs font-medium hover:bg-muted"
              title="Abrir las 3 cuentas reales de chatgpt.com en paralelo"
            >
              <Layers className="h-3.5 w-3.5" />
              3 ChatGPT Reales
            </button>
            {selectedSlot && (
              <button
                type="button"
                onClick={() => handleOpenSetup(selectedSlot)}
                className="inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium text-muted-foreground hover:bg-muted hover:text-foreground"
              >
                <PlugZap className="h-3.5 w-3.5" />
                {selectedSlot.subscribed ? "Conector" : "Conectar"}
              </button>
            )}
            <button
              type="button"
              onClick={() => void loadAll(false)}
              className="inline-flex h-8 w-8 items-center justify-center rounded-lg text-muted-foreground hover:bg-muted hover:text-foreground"
              title="Actualizar"
            >
              <RefreshCw className="h-3.5 w-3.5" />
            </button>
          </div>
        </header>

        {/* Empty State (Exact OpenAI centered hero + composer) OR Thread */}
        {visibleMessages.length === 0 ? (
          <div className="flex flex-1 flex-col items-center justify-center px-4 pb-10">
            <div className="mb-6 flex flex-col items-center gap-3 text-center">
              <OpenAIDotEmblem
                status={selectedSlot ? selectedSlot.connectionStatus : "pool"}
                size="lg"
              />
              <h2 className="text-2xl font-medium tracking-tight">
                {selectedSlot
                  ? selectedSlot.subscribed
                    ? `¿En qué te ayuda Dot #${selectedSlot.slotKey}?`
                    : `Conecta Dot #${selectedSlot.slotKey}`
                  : "¿En qué trabajamos hoy?"}
              </h2>
              {selectedSlot && !selectedSlot.subscribed && (
                <button
                  type="button"
                  onClick={() => handleOpenSetup(selectedSlot)}
                  className="inline-flex items-center gap-1.5 rounded-full bg-foreground px-4 py-1.5 text-xs font-medium text-background transition hover:opacity-90"
                >
                  <PlugZap className="h-3.5 w-3.5" />
                  Conectar {shortEmail(selectedSlot.email)} en 2 pasos
                </button>
              )}
            </div>

            {renderComposer(true)}

            <div className="mt-4 flex flex-wrap items-center justify-center gap-2">
              {[
                "Resumen rápido del estado actual",
                "Analiza esta idea y dame 3 opciones",
                "Revisa mis tareas pendientes",
              ].map((suggestion) => (
                <button
                  key={suggestion}
                  type="button"
                  onClick={() => void handleSend(suggestion)}
                  className="rounded-full border border-border/70 px-3.5 py-1.5 text-xs text-muted-foreground transition hover:bg-muted hover:text-foreground"
                >
                  {suggestion}
                </button>
              ))}
            </div>
          </div>
        ) : (
          <>
            <div className="flex-1 overflow-y-auto px-4 py-6">
              <div className="mx-auto flex max-w-3xl flex-col gap-7">
                {visibleMessages.map((m) => {
                  const slotMeta = slots.find((s) => s.slotKey === m.slot_key);
                  const active = m.status === "pending" || m.status === "in_progress";
                  return (
                    <div key={m.request_id} className="space-y-5">
                      {/* User Message — exact ChatGPT soft right pill */}
                      {m.prompt_text && (
                        <div className="flex justify-end">
                          <div className="max-w-[78%] rounded-3xl bg-muted px-5 py-3 text-[15px] leading-relaxed whitespace-pre-wrap">
                            {m.prompt_text}
                          </div>
                        </div>
                      )}

                      {/* Assistant / Dot Message — clean open OpenAI typography */}
                      <div className="group flex items-start gap-3.5">
                        <div className="mt-0.5">
                          <OpenAIDotEmblem
                            status={active ? "busy" : slotMeta?.connectionStatus ?? "ready"}
                            size="sm"
                          />
                        </div>
                        <div className="min-w-0 flex-1">
                          <div className="mb-1 flex items-center gap-2 text-xs text-muted-foreground">
                            <span className="font-medium text-foreground">Dot #{m.slot_key}</span>
                            <span>{shortEmail(m.account_email)}</span>
                            {m.direction === "push" && (
                              <span className="rounded-full bg-muted px-2 py-0.5 text-[10px]">Notificación</span>
                            )}
                            {active && (
                              <button
                                type="button"
                                onClick={() => void handleCancel(m.request_id)}
                                className="rounded-full border border-border/80 px-2 py-0.5 text-[10px] hover:bg-muted hover:text-foreground"
                              >
                                Detener
                              </button>
                            )}
                          </div>

                          <ThinkingAccordion progress={m.progress} active={active} />

                          {m.reply_text && (
                            <div className="text-[15px] leading-7 whitespace-pre-wrap text-foreground/95">
                              {m.reply_text}
                            </div>
                          )}

                          {m.error_message && (
                            <div className="mt-2 rounded-xl border border-rose-500/30 bg-rose-500/10 px-3.5 py-2 text-xs text-rose-500">
                              {m.error_message}
                            </div>
                          )}

                          {m.reply_text && (
                            <div className="mt-2 flex items-center gap-1 opacity-0 transition group-hover:opacity-100">
                              <button
                                type="button"
                                onClick={() => {
                                  void navigator.clipboard.writeText(m.reply_text ?? "");
                                  toast.success("Respuesta copiada");
                                }}
                                className="inline-flex h-7 w-7 items-center justify-center rounded-lg text-muted-foreground hover:bg-muted hover:text-foreground"
                                title="Copiar"
                              >
                                <Copy className="h-3.5 w-3.5" />
                              </button>
                            </div>
                          )}
                        </div>
                      </div>
                    </div>
                  );
                })}
                <div ref={chatEndRef} />
              </div>
            </div>

            {/* Bottom Floating OpenAI Composer */}
            <div className="shrink-0 px-4 pt-2 pb-4">{renderComposer(false)}</div>
          </>
        )}
      </div>

      {/* Ultra-Clean OpenAI-Style Connector Modal */}
      {activeSetupSlot && overview && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4 backdrop-blur-xs">
          <div className="w-full max-w-lg rounded-2xl border border-border bg-card p-6 shadow-2xl">
            <div className="mb-5 flex items-center justify-between gap-3">
              <div className="flex items-center gap-3">
                <OpenAIDotEmblem status={activeSetupSlot.connectionStatus} size="md" />
                <div>
                  <h3 className="text-sm font-semibold">
                    Dot #{activeSetupSlot.slotKey} · {activeSetupSlot.email}
                  </h3>
                  <p className="text-xs text-muted-foreground">
                    Conecta este Dot en 2 pasos (OAuth automático)
                  </p>
                </div>
              </div>
              <button
                type="button"
                onClick={() => setSetupSlotKey(null)}
                className="rounded-lg p-1.5 text-muted-foreground hover:bg-muted hover:text-foreground"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            {!overview.config.publicBaseUrl && (
              <div className="mb-4 flex items-center justify-between gap-3 rounded-xl border border-border bg-muted/40 p-3">
                <span className="text-xs text-muted-foreground">Enciende el túnel HTTPS para generar la URL:</span>
                <button
                  type="button"
                  onClick={() => void handleToggleTunnel()}
                  disabled={tunnelBusy}
                  className="inline-flex shrink-0 items-center gap-1.5 rounded-full bg-foreground px-3.5 py-1.5 text-xs font-medium text-background"
                >
                  {tunnelBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Sparkles className="h-3.5 w-3.5" />}
                  Encender Túnel
                </button>
              </div>
            )}

            <div className="space-y-4">
              <CopyLine label="1. Pega esta URL en chatgpt.com/plugins y dale Aprobar" value={activeSetupSlot.mcpUrl} />
              <CopyLine
                label="2. Pega esta frase 1 vez en el chat de tu Dot"
                value={activeSetupSlot.subscribePrompt}
                mono={false}
              />

              <div className="flex items-center justify-between pt-1">
                <a
                  href="https://chatgpt.com/plugins"
                  target="_blank"
                  rel="noreferrer"
                  className="inline-flex items-center gap-1.5 rounded-full bg-foreground px-4 py-2 text-xs font-medium text-background transition hover:opacity-90"
                >
                  Abrir chatgpt.com/plugins
                  <ExternalLink className="h-3.5 w-3.5" />
                </a>

                <div className="flex items-center gap-2">
                  {(activeSetupSlot.oauthConnected || activeSetupSlot.subscribed) && (
                    <button
                      type="button"
                      onClick={() => void handleDisconnect(activeSetupSlot.slotKey)}
                      className="inline-flex items-center gap-1 rounded-lg px-2.5 py-1.5 text-xs text-rose-500 hover:bg-rose-500/10"
                    >
                      <Unplug className="h-3.5 w-3.5" />
                      Desconectar
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={() => setShowManualOAuth((v) => !v)}
                    className="text-xs text-muted-foreground hover:text-foreground"
                  >
                    {showManualOAuth ? "Ocultar avanzado" : "Avanzado"}
                  </button>
                </div>
              </div>

              {showManualOAuth && (
                <div className="space-y-2.5 rounded-xl border border-border/70 bg-muted/30 p-3">
                  <div className="grid gap-2 sm:grid-cols-2">
                    <CopyLine label="Client ID" value={activeSetupSlot.clientId} />
                    <CopyLine label="Scopes" value={activeSetupSlot.scopes} />
                    <CopyLine label="Authorize URL" value={activeSetupSlot.authorizeUrl} />
                    <CopyLine label="Token URL" value={activeSetupSlot.tokenUrl} />
                  </div>
                  <div className="flex gap-2">
                    <input
                      type="url"
                      value={redirectUriDraft}
                      onChange={(e) => setRedirectUriDraft(e.target.value)}
                      placeholder="Callback URI (opcional)"
                      className="flex-1 rounded-lg border bg-background px-2.5 py-1.5 font-mono text-xs outline-none"
                    />
                    <button
                      type="button"
                      onClick={() => void handleSaveSlot(activeSetupSlot.slotKey)}
                      className="rounded-lg bg-foreground px-3 py-1.5 text-xs font-medium text-background"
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
