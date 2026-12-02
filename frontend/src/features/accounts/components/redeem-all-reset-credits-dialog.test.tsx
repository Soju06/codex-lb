import { HttpResponse, http } from "msw";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { RedeemAllResetCreditsDialog } from "@/features/accounts/components/redeem-all-reset-credits-dialog";
import { useAccountMutations } from "@/features/accounts/hooks/use-accounts";
import type { RedeemAllTarget } from "@/features/accounts/redeem-all";
import { useDialogState } from "@/hooks/use-dialog-state";
import { usePrivacyStore } from "@/hooks/use-privacy";
import { server } from "@/test/mocks/server";

const { toastSuccess, toastError, toastWarning } = vi.hoisted(() => ({
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
  toastWarning: vi.fn(),
}));

vi.mock("sonner", () => ({
  toast: { success: toastSuccess, error: toastError, warning: toastWarning },
}));

const TARGETS: RedeemAllTarget[] = [
  { accountId: "acc_a", label: "Alpha", email: "a@example.com", availableResetCredits: 2 },
  { accountId: "acc_b", label: "Beta", email: "b@example.com", availableResetCredits: 1 },
];

const consumeUrl = (accountId: string) => `/api/accounts/${accountId}/rate-limit-reset-credits/consume`;

function DialogHarness({
  onOpenChange,
  targets,
}: {
  onOpenChange: (open: boolean) => void;
  targets: RedeemAllTarget[];
}) {
  const { redeemAllResetCreditsMutation } = useAccountMutations();
  return (
    <RedeemAllResetCreditsDialog
      open
      onOpenChange={onOpenChange}
      targets={targets}
      redeemAllMutation={redeemAllResetCreditsMutation}
    />
  );
}

// Mirrors AccountsPage: the page owns the mutation and mounts the dialog only
// while it is open.
function PageHarness({ targets }: { targets: RedeemAllTarget[] }) {
  const { redeemAllResetCreditsMutation } = useAccountMutations();
  const dialog = useDialogState<RedeemAllTarget[]>();
  return (
    <>
      <button type="button" onClick={() => dialog.show(targets)}>
        Open redeem all
      </button>
      {dialog.data ? (
        <RedeemAllResetCreditsDialog
          open={dialog.open}
          targets={dialog.data}
          redeemAllMutation={redeemAllResetCreditsMutation}
          onOpenChange={dialog.onOpenChange}
        />
      ) : null}
    </>
  );
}

function renderWithQueryClient(ui: ReactNode) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  render(<QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>);
}

function renderDialog(onOpenChange = vi.fn(), targets = TARGETS) {
  renderWithQueryClient(<DialogHarness onOpenChange={onOpenChange} targets={targets} />);
  return onOpenChange;
}

describe("RedeemAllResetCreditsDialog", () => {
  it("lists every account and credit count before anything is redeemed", () => {
    renderDialog();

    expect(screen.getByText("Alpha")).toBeInTheDocument();
    expect(screen.getByText("2 credits available")).toBeInTheDocument();
    expect(screen.getByText("Beta")).toBeInTheDocument();
    expect(screen.getByText("1 credit available")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Redeem on 2 accounts" })).toBeEnabled();
  });

  it("redeems each account once with its own request id and closes when all succeed", async () => {
    const user = userEvent.setup();
    const seen: Array<{ accountId: string; body: unknown }> = [];
    for (const accountId of ["acc_a", "acc_b"]) {
      server.use(
        http.post(consumeUrl(accountId), async ({ request }) => {
          seen.push({ accountId, body: await request.json() });
          return HttpResponse.json({ code: "reset", windowsReset: 1, redeemedAt: "2026-01-01T12:00:00.000Z" });
        }),
      );
    }
    const onOpenChange = renderDialog();

    await user.click(screen.getByRole("button", { name: "Redeem on 2 accounts" }));

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(seen.map((call) => call.accountId)).toEqual(["acc_a", "acc_b"]);
    const requestIds = seen.map((call) => (call.body as { redeemRequestId: string }).redeemRequestId);
    expect(requestIds.every((id) => typeof id === "string" && id.length > 0)).toBe(true);
    expect(new Set(requestIds).size).toBe(2);
    expect(toastSuccess).toHaveBeenCalledWith("Redeemed a reset credit on 2 accounts");
  });

  it("keeps going after a failure and reports per-account results", async () => {
    const user = userEvent.setup();
    const betaCalled = vi.fn();
    server.use(
      http.post(consumeUrl("acc_a"), () =>
        HttpResponse.json(
          { error: { code: "no_available_reset_credit", message: "No available reset credit" } },
          { status: 409 },
        ),
      ),
      http.post(consumeUrl("acc_b"), () => {
        betaCalled();
        return HttpResponse.json({ code: "reset", windowsReset: 1, redeemedAt: "2026-01-01T12:00:00.000Z" });
      }),
    );
    const onOpenChange = renderDialog();

    await user.click(screen.getByRole("button", { name: "Redeem on 2 accounts" }));

    expect(await screen.findByText("No available reset credit")).toBeInTheDocument();
    expect(betaCalled).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Redeemed")).toBeInTheDocument();
    expect(screen.getByText("Failed")).toBeInTheDocument();
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(toastWarning).toHaveBeenCalledWith("Redeemed on 1 of 2 accounts; 1 failed");

    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("distinguishes duplicate email labels while keeping them blurred", () => {
    const previous = usePrivacyStore.getState().blurred;
    usePrivacyStore.setState({ blurred: true });
    try {
      renderDialog(vi.fn(), TARGETS.map((target) => ({
        ...target, label: "same@example.com", email: "same@example.com",
      })));

      expect(screen.getByText("acc_a")).toBeInTheDocument();
      expect(screen.getByText("acc_b")).toBeInTheDocument();
      for (const label of screen.getAllByText("same@example.com")) {
        expect(label).toHaveClass("privacy-blur");
      }
    } finally {
      act(() => usePrivacyStore.setState({ blurred: previous }));
    }
  });

  it.each([
    ["no_credit", "No usage reset credits available"],
    ["already_redeemed", "Usage reset was already applied"],
  ])("reports %s as a failed redemption", async (code, message) => {
    const user = userEvent.setup();
    server.use(
      http.post(consumeUrl("acc_a"), () =>
        HttpResponse.json({ code, windowsReset: 0, redeemedAt: null }),
      ),
      http.post(consumeUrl("acc_b"), () =>
        HttpResponse.json({ code: "reset", windowsReset: 1, redeemedAt: "2026-01-01T12:00:00.000Z" }),
      ),
    );
    const onOpenChange = renderDialog();

    await user.click(screen.getByRole("button", { name: "Redeem on 2 accounts" }));

    expect(await screen.findByText("Failed")).toBeInTheDocument();
    expect(screen.getByText(message)).toBeInTheDocument();
    expect(screen.getByText("Redeemed")).toBeInTheDocument();
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(toastWarning).toHaveBeenCalledWith("Redeemed on 1 of 2 accounts; 1 failed");
  });

  it("retries an unanswered account with the same request id after the dialog is reopened", async () => {
    const user = userEvent.setup();
    const requestIds: Record<string, string[]> = { acc_a: [], acc_b: [] };
    let alphaAnswered = false;
    server.use(
      http.post(consumeUrl("acc_a"), async ({ request }) => {
        requestIds.acc_a.push(((await request.json()) as { redeemRequestId: string }).redeemRequestId);
        if (!alphaAnswered) {
          alphaAnswered = true;
          return HttpResponse.error();
        }
        return HttpResponse.json({ code: "already_redeemed", windowsReset: 0, redeemedAt: null });
      }),
      http.post(consumeUrl("acc_b"), async ({ request }) => {
        requestIds.acc_b.push(((await request.json()) as { redeemRequestId: string }).redeemRequestId);
        return HttpResponse.json({ code: "reset", windowsReset: 1, redeemedAt: "2026-01-01T12:00:00.000Z" });
      }),
    );
    renderWithQueryClient(<PageHarness targets={TARGETS} />);

    await user.click(screen.getByRole("button", { name: "Open redeem all" }));
    await user.click(screen.getByRole("button", { name: "Redeem on 2 accounts" }));
    expect(await screen.findByText("Failed")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument());

    await user.click(screen.getByRole("button", { name: "Open redeem all" }));
    // The earlier run's results are gone, so the reopened dialog asks again.
    expect(screen.queryByText("Failed")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Redeem on 2 accounts" }));

    expect(await screen.findByText("Usage reset was already applied")).toBeInTheDocument();
    expect(requestIds.acc_a).toHaveLength(2);
    expect(requestIds.acc_a[1]).toBe(requestIds.acc_a[0]);
    expect(requestIds.acc_b).toHaveLength(2);
    expect(requestIds.acc_b[1]).not.toBe(requestIds.acc_b[0]);
  });
});
