import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { StickyReassignDialog } from "@/features/sticky-sessions/components/sticky-reassign-dialog";
import { listAccounts } from "@/features/accounts/api";
import { REASSIGN_STICKY_SESSION_TIMEOUT_MS, reassignStickySession } from "@/features/sticky-sessions/api";
import { createAccountSummary } from "@/test/mocks/factories";

vi.mock("@/features/accounts/api", () => ({ listAccounts: vi.fn() }));
vi.mock("@/features/sticky-sessions/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/features/sticky-sessions/api")>()),
  reassignStickySession: vi.fn(),
}));

describe("StickyReassignDialog", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it.each([false, true])("switches a viewed soft owner and shows conflicts: %s", async (conflict) => {
    const user = userEvent.setup();
    vi.mocked(listAccounts).mockResolvedValue({ accounts: [
      createAccountSummary({ accountId: "owner", displayName: "Current" }),
      createAccountSummary({ accountId: "target", displayName: "Available" }),
      createAccountSummary({ accountId: "paused", status: "paused", displayName: "Paused" }),
      createAccountSummary({ accountId: "preserved", routingPolicy: "preserve", displayName: "Preserved" }),
    ] });
    vi.mocked(reassignStickySession).mockReset();
    if (conflict) vi.mocked(reassignStickySession).mockRejectedValue(new Error("Mapping changed; reload"));
    else vi.mocked(reassignStickySession).mockResolvedValue({ status: "reassigned", accountId: "target" });
    const onClose = vi.fn();
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    render(<QueryClientProvider client={queryClient}><StickyReassignDialog entry={{
      key: "cache-thread", kind: "prompt_cache", accountId: "owner", displayName: "Current",
      createdAt: "2026-10-01T00:00:00Z", updatedAt: "2026-10-01T00:00:00Z", expiresAt: null, isStale: false,
    }} onClose={onClose} /></QueryClientProvider>);
    await waitFor(() => expect(screen.getByRole("combobox", { name: "Target account" })).toBeEnabled());
    await user.click(screen.getByRole("combobox", { name: "Target account" }));
    expect(screen.queryByRole("option", { name: /Paused|Preserved|Current/ })).not.toBeInTheDocument();
    await user.click(screen.getByRole("option", { name: /Available/ }));
    await user.click(screen.getByRole("button", { name: "Switch account" }));
    await waitFor(() => expect(reassignStickySession).toHaveBeenCalledWith(
      { key: "cache-thread", kind: "prompt_cache", expectedAccountId: "owner", accountId: "target" },
      { signal: expect.any(AbortSignal), timeoutMs: REASSIGN_STICKY_SESSION_TIMEOUT_MS },
    ));
    if (conflict) {
      expect(await screen.findByText("Mapping changed; reload")).toBeInTheDocument();
      expect(onClose).not.toHaveBeenCalled();
    } else await waitFor(() => expect(onClose).toHaveBeenCalledOnce());
    queryClient.clear();
  });

  it("clears the previous target error when selecting a different target", async () => {
    const user = userEvent.setup();
    vi.mocked(listAccounts).mockResolvedValue({
      accounts: [
        createAccountSummary({ accountId: "owner", displayName: "Current" }),
        createAccountSummary({ accountId: "target-b", displayName: "Target B" }),
        createAccountSummary({ accountId: "target-c", displayName: "Target C" }),
      ],
    });
    vi.mocked(reassignStickySession).mockReset();
    vi.mocked(reassignStickySession)
      .mockRejectedValueOnce(new Error("Target account is unavailable for routing"))
      .mockResolvedValueOnce({ status: "reassigned", accountId: "target-c" });
    const onClose = vi.fn();
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <StickyReassignDialog
          entry={{
            key: "cache-thread",
            kind: "prompt_cache",
            accountId: "owner",
            displayName: "Current",
            createdAt: "2026-10-01T00:00:00Z",
            updatedAt: "2026-10-01T00:00:00Z",
            expiresAt: null,
            isStale: false,
          }}
          onClose={onClose}
        />
      </QueryClientProvider>,
    );

    await waitFor(() => expect(screen.getByRole("combobox", { name: "Target account" })).toBeEnabled());
    await user.click(screen.getByRole("combobox", { name: "Target account" }));
    await user.click(screen.getByRole("option", { name: /Target B/ }));
    await user.click(screen.getByRole("button", { name: "Switch account" }));

    expect(await screen.findByText("Target account is unavailable for routing")).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();

    await user.click(screen.getByRole("combobox", { name: "Target account" }));
    await user.click(screen.getByRole("option", { name: /Target C/ }));

    expect(screen.queryByText("Target account is unavailable for routing")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Switch account" }));
    await waitFor(() => expect(reassignStickySession).toHaveBeenLastCalledWith(
      {
        key: "cache-thread",
        kind: "prompt_cache",
        expectedAccountId: "owner",
        accountId: "target-c",
      },
      { signal: expect.any(AbortSignal), timeoutMs: REASSIGN_STICKY_SESSION_TIMEOUT_MS },
    ));
    await waitFor(() => expect(onClose).toHaveBeenCalledOnce());
    queryClient.clear();
  });

  it("closes immediately without waiting for sticky-sessions list invalidation", async () => {
    const user = userEvent.setup();
    vi.mocked(listAccounts).mockResolvedValue({
      accounts: [
        createAccountSummary({ accountId: "owner", displayName: "Current" }),
        createAccountSummary({ accountId: "target", displayName: "Available" }),
      ],
    });
    vi.mocked(reassignStickySession).mockReset();
    vi.mocked(reassignStickySession).mockResolvedValue({ status: "reassigned", accountId: "target" });
    const onClose = vi.fn();
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    const invalidateSpy = vi
      .spyOn(queryClient, "invalidateQueries")
      .mockImplementation(() => new Promise(() => {}));

    render(
      <QueryClientProvider client={queryClient}>
        <StickyReassignDialog
          entry={{
            key: "cache-thread",
            kind: "prompt_cache",
            accountId: "owner",
            displayName: "Current",
            createdAt: "2026-10-01T00:00:00Z",
            updatedAt: "2026-10-01T00:00:00Z",
            expiresAt: null,
            isStale: false,
          }}
          onClose={onClose}
        />
      </QueryClientProvider>,
    );

    await waitFor(() => expect(screen.getByRole("combobox", { name: "Target account" })).toBeEnabled());
    await user.click(screen.getByRole("combobox", { name: "Target account" }));
    await user.click(screen.getByRole("option", { name: /Available/ }));
    await user.click(screen.getByRole("button", { name: "Switch account" }));

    await waitFor(() => expect(onClose).toHaveBeenCalledOnce());
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["sticky-sessions", "list"] });
    queryClient.clear();
  });

  it("times out stalled switch requests, restores dismissal, and invalidates sticky-sessions before retry", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    vi.mocked(listAccounts).mockResolvedValue({
      accounts: [
        createAccountSummary({ accountId: "owner", displayName: "Current" }),
        createAccountSummary({ accountId: "target", displayName: "Available" }),
      ],
    });
    let capturedSignal: AbortSignal | undefined;
    vi.mocked(reassignStickySession).mockReset();
    vi.mocked(reassignStickySession).mockImplementation((_payload, options) => {
      capturedSignal = options?.signal;
      return new Promise(() => {});
    });

    const onClose = vi.fn();
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries").mockResolvedValue(undefined);

    render(
      <QueryClientProvider client={queryClient}>
        <StickyReassignDialog
          entry={{
            key: "cache-thread",
            kind: "prompt_cache",
            accountId: "owner",
            displayName: "Current",
            createdAt: "2026-10-01T00:00:00Z",
            updatedAt: "2026-10-01T00:00:00Z",
            expiresAt: null,
            isStale: false,
          }}
          onClose={onClose}
        />
      </QueryClientProvider>,
    );

    await waitFor(() => expect(screen.getByRole("combobox", { name: "Target account" })).toBeEnabled());
    await user.click(screen.getByRole("combobox", { name: "Target account" }));
    await user.click(screen.getByRole("option", { name: /Available/ }));
    await user.click(screen.getByRole("button", { name: "Switch account" }));

    await waitFor(() => expect(reassignStickySession).toHaveBeenCalledTimes(1));
    expect(capturedSignal?.aborted).toBe(false);
    expect(screen.getByRole("button", { name: "Switch account" })).toBeDisabled();
    expect(screen.getByRole("combobox", { name: "Target account" })).toBeDisabled();

    // Dismissal is blocked while pending.
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(onClose).not.toHaveBeenCalled();

    // Bounded timeout aborts the request, clears pending state, refreshes the list, and shows an error.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(REASSIGN_STICKY_SESSION_TIMEOUT_MS);
    });

    expect(capturedSignal?.aborted).toBe(true);
    expect(
      await screen.findByText("Switch request timed out. Refreshing sticky sessions; check the current owner before retrying."),
    ).toBeInTheDocument();
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["sticky-sessions", "list"] });
    expect(screen.getByRole("button", { name: "Switch account" })).toBeEnabled();
    expect(screen.getByRole("combobox", { name: "Target account" })).toBeEnabled();

    // Dismissal is restored after timeout.
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledOnce();
    queryClient.clear();
  });

  it("aborts pending request and clears timer on unmount", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    const clearTimeoutSpy = vi.spyOn(globalThis, "clearTimeout");
    vi.mocked(listAccounts).mockResolvedValue({
      accounts: [
        createAccountSummary({ accountId: "owner", displayName: "Current" }),
        createAccountSummary({ accountId: "target", displayName: "Available" }),
      ],
    });
    let capturedSignal: AbortSignal | undefined;
    vi.mocked(reassignStickySession).mockReset();
    vi.mocked(reassignStickySession).mockImplementation((_payload, options) => {
      capturedSignal = options?.signal;
      return new Promise(() => {});
    });

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    const { unmount } = render(
      <QueryClientProvider client={queryClient}>
        <StickyReassignDialog
          entry={{
            key: "cache-thread",
            kind: "prompt_cache",
            accountId: "owner",
            displayName: "Current",
            createdAt: "2026-10-01T00:00:00Z",
            updatedAt: "2026-10-01T00:00:00Z",
            expiresAt: null,
            isStale: false,
          }}
          onClose={vi.fn()}
        />
      </QueryClientProvider>,
    );

    await waitFor(() => expect(screen.getByRole("combobox", { name: "Target account" })).toBeEnabled());
    await user.click(screen.getByRole("combobox", { name: "Target account" }));
    await user.click(screen.getByRole("option", { name: /Available/ }));
    await user.click(screen.getByRole("button", { name: "Switch account" }));

    await waitFor(() => expect(reassignStickySession).toHaveBeenCalledTimes(1));
    expect(capturedSignal?.aborted).toBe(false);

    unmount();
    expect(capturedSignal?.aborted).toBe(true);
    expect(clearTimeoutSpy).toHaveBeenCalled();
    clearTimeoutSpy.mockRestore();
    queryClient.clear();
  });
});
