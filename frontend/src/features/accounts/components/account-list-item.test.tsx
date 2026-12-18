import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AccountListItem } from "@/features/accounts/components/account-list-item";
import { useAccountQuotaDisplayStore } from "@/hooks/use-account-quota-display";
import { createAccountSummary } from "@/test/mocks/factories";

describe("AccountListItem", () => {
  it("keeps seller links outside the selection button and does not select on link activation", async () => {
    vi.useRealTimers();
    const user = userEvent.setup({ delay: null });
    const onSelect = vi.fn();
    render(<AccountListItem account={createAccountSummary({ subscriptionExpiresOn: "2026-12-15", sellerUrl: "https://example.com/cabinet" })} selected={false} onSelect={onSelect} />);
    const link = screen.getByRole("link", { name: "Open seller cabinet" });
    expect(link.closest("button")).toBeNull();
    fireEvent.click(link);
    expect(onSelect).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button"));
    expect(onSelect).toHaveBeenCalledWith("acc_primary");
    onSelect.mockClear();
    fireEvent.click(screen.getByText(/Warm-up off/));
    expect(onSelect).toHaveBeenCalledOnce();
    expect(screen.getByRole("button")).toHaveAccessibleDescription(/Warm-up off/);
    screen.getByRole("button").focus();
    await user.keyboard("{Enter} ");
    expect(onSelect).toHaveBeenCalledTimes(3);
    await user.tab();
    expect(link).toHaveFocus();
  });
  beforeEach(() => {
    useAccountQuotaDisplayStore.setState({ quotaDisplay: "both" });
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-01-01T12:00:00.000Z"));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("renders neutral quota track when secondary remaining percent is unknown", () => {
    const account = createAccountSummary({
      usage: {
        primaryRemainingPercent: 82,
        secondaryRemainingPercent: null,
      },
    });

    render(<AccountListItem account={account} selected={false} onSelect={vi.fn()} />);

    expect(screen.getByTestId("mini-quota-track-weekly")).toHaveClass("bg-muted");
    expect(screen.queryByTestId("mini-quota-track-weekly-fill")).not.toBeInTheDocument();
    expect(screen.getByText("5h")).toBeInTheDocument();
    expect(screen.getByText("Weekly")).toBeInTheDocument();
    expect(screen.getByText("Reset in 1h")).toBeInTheDocument();
    expect(screen.getByText("Reset in 1d")).toBeInTheDocument();
  });

  it("renders a guest-masked summary without ChatGPT account or workspace ids", () => {
    const account = createAccountSummary({
      email: "p***@example.com",
      displayName: "p***@example.com",
      chatgptAccountId: null,
      workspaceId: null,
      workspaceLabel: null,
    });

    render(<AccountListItem account={account} selected={false} onSelect={vi.fn()} />);

    expect(screen.getByText("p***@example.com")).toBeInTheDocument();
    expect(screen.getByText(/Personal \/ unknown workspace/)).toBeInTheDocument();
    expect(screen.queryByText(/chatgpt_acc_primary/)).not.toBeInTheDocument();
  });

  it("omits the 5h row for weekly-only accounts", () => {
    const account = createAccountSummary({
      usage: {
        primaryRemainingPercent: null,
        secondaryRemainingPercent: 73,
      },
      resetAtPrimary: null,
      resetAtSecondary: "2026-01-02T12:00:00.000Z",
      windowMinutesPrimary: null,
      windowMinutesSecondary: 10_080,
    });

    render(<AccountListItem account={account} selected={false} onSelect={vi.fn()} />);

    expect(screen.queryByText("5h")).not.toBeInTheDocument();
    expect(screen.getByText("Weekly")).toBeInTheDocument();
    expect(screen.getByText("Reset in 1d")).toBeInTheDocument();
  });

  it("shows only the monthly row for monthly-only accounts", () => {
    const account = createAccountSummary({
      planType: "free",
      usage: {
        primaryRemainingPercent: null,
        secondaryRemainingPercent: null,
        monthlyRemainingPercent: 73,
      },
      resetAtPrimary: null,
      resetAtSecondary: null,
      resetAtMonthly: "2026-01-31T12:00:00.000Z",
      windowMinutesPrimary: null,
      windowMinutesSecondary: null,
      windowMinutesMonthly: 43_200,
    });

    render(<AccountListItem account={account} selected={false} onSelect={vi.fn()} />);

    expect(screen.queryByText("5h")).not.toBeInTheDocument();
    expect(screen.queryByText("Weekly")).not.toBeInTheDocument();
    expect(screen.getByText("Monthly")).toBeInTheDocument();
  });

  it("renders legacy primary quota data without window metadata", () => {
    const account = createAccountSummary({
      usage: {
        primaryRemainingPercent: 64,
        secondaryRemainingPercent: null,
      },
      resetAtPrimary: "2026-01-01T13:00:00.000Z",
      resetAtSecondary: null,
      windowMinutesPrimary: null,
      windowMinutesSecondary: null,
    });

    render(<AccountListItem account={account} selected={false} onSelect={vi.fn()} />);

    expect(screen.getByText("5h")).toBeInTheDocument();
    expect(screen.getByTestId("mini-quota-track-5h-fill")).toHaveStyle({ width: "64%" });
    expect(screen.getByText("Reset in 1h")).toBeInTheDocument();
    expect(screen.queryByText("Weekly")).not.toBeInTheDocument();
  });

  it("does not duplicate unavailable reset labels", () => {
    const account = createAccountSummary({
      usage: {
        primaryRemainingPercent: 64,
        secondaryRemainingPercent: null,
      },
      resetAtPrimary: null,
      resetAtSecondary: null,
      windowMinutesPrimary: 300,
      windowMinutesSecondary: null,
    });

    render(<AccountListItem account={account} selected={false} onSelect={vi.fn()} />);

    expect(screen.getByText("Reset --")).toBeInTheDocument();
    expect(screen.queryByText("Reset Reset unavailable")).not.toBeInTheDocument();
  });

  it("shows only the 5h row when the account quota preference is 5h", () => {
    useAccountQuotaDisplayStore.setState({ quotaDisplay: "5h" });

    const account = createAccountSummary({
      usage: {
        primaryRemainingPercent: 82,
        secondaryRemainingPercent: 73,
      },
    });

    render(<AccountListItem account={account} selected={false} onSelect={vi.fn()} />);

    expect(screen.getByText("5h")).toBeInTheDocument();
    expect(screen.queryByText("Weekly")).not.toBeInTheDocument();
  });

  it("renders quota fill when secondary remaining percent is available", () => {
    const account = createAccountSummary({
      usage: {
        primaryRemainingPercent: 82,
        secondaryRemainingPercent: 73,
      },
    });

    render(<AccountListItem account={account} selected={false} onSelect={vi.fn()} />);

    expect(screen.getByTestId("mini-quota-track-weekly-fill")).toHaveStyle({ width: "73%" });
  });

  it("marks burn-first accounts in the list", () => {
    const account = createAccountSummary({ routingPolicy: "burn_first" });

    render(<AccountListItem account={account} selected={false} onSelect={vi.fn()} />);

    expect(screen.getByText("Burn first")).toBeInTheDocument();
  });

  it("marks preserved accounts in the list", () => {
    const account = createAccountSummary({ routingPolicy: "preserve" });

    render(<AccountListItem account={account} selected={false} onSelect={vi.fn()} />);

    expect(screen.getByText("Preserve")).toBeInTheDocument();
  });

  it("marks normal accounts in the list", () => {
    const account = createAccountSummary({ routingPolicy: "normal" });

    render(<AccountListItem account={account} selected={false} onSelect={vi.fn()} />);

    expect(screen.getByText("Normal")).toBeInTheDocument();
  });

  it("hides routing policy badges for accounts that require operator recovery", () => {
    const { rerender } = render(
      <AccountListItem
        account={createAccountSummary({ routingPolicy: "normal", status: "reauth_required" })}
        selected={false}
        onSelect={vi.fn()}
      />,
    );

    expect(screen.getByText("Re-auth required")).toBeInTheDocument();
    expect(screen.queryByText("Normal")).not.toBeInTheDocument();

    rerender(
      <AccountListItem
        account={createAccountSummary({ routingPolicy: "preserve", status: "deactivated" })}
        selected={false}
        onSelect={vi.fn()}
      />,
    );

    expect(screen.getByText("Deactivated")).toBeInTheDocument();
    expect(screen.queryByText("Preserve")).not.toBeInTheDocument();
  });

  it("keeps workspace context visible when a display alias uses the email subtitle", () => {
    const account = createAccountSummary({
      displayName: "Work seat",
      email: "work@example.com",
      planType: "team",
      chatgptAccountId: null,
      workspaceLabel: "Design Workspace",
      seatType: "member",
    });

    render(<AccountListItem account={account} selected={false} onSelect={vi.fn()} />);

    expect(screen.getByText("Work seat")).toBeInTheDocument();
    expect(
      screen.getByText((_, element) => element?.textContent === "work@example.com | Team | Design Workspace | Member"),
    ).toBeInTheDocument();
  });

  it("uses ChatGPT account id before workspace metadata or unknown fallback", () => {
    const account = createAccountSummary({
      planType: "team",
      workspaceId: "legacy-workspace-id",
      workspaceLabel: "Legacy Workspace",
      chatgptAccountId: "chatgpt-workspace-123",
    });

    render(<AccountListItem account={account} selected={false} onSelect={vi.fn()} />);

    expect(screen.getByText("Team | chatgpt-workspace-123")).toBeInTheDocument();
    expect(screen.queryByText(/Legacy Workspace/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Personal \/ unknown workspace/)).not.toBeInTheDocument();
  });

  it("shows a reset-credit badge capped at 99+", () => {
    const account = createAccountSummary({ availableResetCredits: 120 });

    render(<AccountListItem account={account} selected={false} onSelect={vi.fn()} />);

    expect(screen.getByText("99+")).toBeInTheDocument();
  });

  it("shows the reset-credit badge count when below the cap", () => {
    const account = createAccountSummary({ availableResetCredits: 3 });

    render(<AccountListItem account={account} selected={false} onSelect={vi.fn()} />);

    expect(screen.getByText("3")).toBeInTheDocument();
  });

  it("hides the reset-credit badge when no credits are available", () => {
    const account = createAccountSummary({ availableResetCredits: 0 });

    render(<AccountListItem account={account} selected={false} onSelect={vi.fn()} />);

    expect(screen.queryByText("99+")).not.toBeInTheDocument();
  });

  it("explains that Active is the displayed status, not per-request eligibility", () => {
    const account = createAccountSummary({ status: "active" });

    render(<AccountListItem account={account} selected={false} onSelect={vi.fn()} />);

    // The hint lives on the focusable row (accessible description for
    // keyboard/screen-reader users) and on the badge for pointer hover.
    const hints = screen.getAllByTitle(/Active is the account's displayed status/i);
    expect(hints.length).toBeGreaterThan(0);
    expect(screen.getByRole("button")).toHaveAttribute(
      "title",
      expect.stringMatching(/Active is the account's displayed status/i),
    );
  });

  it("omits the eligibility hint for non-active statuses", () => {
    const account = createAccountSummary({ status: "paused" });

    render(<AccountListItem account={account} selected={false} onSelect={vi.fn()} />);

    expect(screen.queryByTitle(/Active is the account's displayed status/i)).not.toBeInTheDocument();
    expect(screen.getByRole("button")).not.toHaveAttribute("title");
  });

  it("hides the reset-credit badge when badge display is disabled", () => {
    const account = createAccountSummary({ availableResetCredits: 3 });

    render(
      <AccountListItem
        account={account}
        selected={false}
        showResetCreditBadge={false}
        onSelect={vi.fn()}
      />,
    );

    expect(screen.queryByText("3")).not.toBeInTheDocument();
  });
});
