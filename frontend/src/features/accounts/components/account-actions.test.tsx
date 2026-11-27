import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { AccountActions } from "@/features/accounts/components/account-actions";
import { useAuthStore } from "@/features/auth/hooks/use-auth";
import { ADMIN_PERMISSIONS, OPERATOR_PERMISSIONS, createAccountSummary } from "@/test/mocks/factories";

describe("AccountActions", () => {
  it.each([
    ["shows", ADMIN_PERMISSIONS, true],
    ["hides", OPERATOR_PERMISSIONS, false],
  ])("%s the Export action according to accounts:export", (_label, permissions, visible) => {
    useAuthStore.setState({ permissions });

    render(
      <AccountActions
        account={createAccountSummary()}
        busy={false}
        onPause={vi.fn()}
        onResume={vi.fn()}
        onProbe={vi.fn()}
        onDelete={vi.fn()}
        onReauth={vi.fn()}
        onExportAuth={vi.fn()}
        onResetCredit={vi.fn()}
        onSecurityWorkAuthorizedChange={vi.fn()}
        onLimitWarmupChange={vi.fn()}
        onRoutingPolicyChange={vi.fn()}
        onSequentialDrainPriorityChange={vi.fn()}
      />,
    );

    expect(screen.queryByRole("button", { name: /Export/ }) !== null).toBe(visible);
    useAuthStore.setState({ permissions: [] });
  });

  it("renders an explicit routing policy selector", async () => {
    const onRoutingPolicyChange = vi.fn();
    const account = createAccountSummary({ routingPolicy: "normal" });

    render(
      <AccountActions
        account={account}
        busy={false}
        onPause={vi.fn()}
        onResume={vi.fn()}
        onProbe={vi.fn()}
        onDelete={vi.fn()}
        onReauth={vi.fn()}
        onExportAuth={vi.fn()}
        onResetCredit={vi.fn()}
        onSecurityWorkAuthorizedChange={vi.fn()}
        onLimitWarmupChange={vi.fn()}
        onRoutingPolicyChange={onRoutingPolicyChange}
        onSequentialDrainPriorityChange={vi.fn()}
      />,
    );

    expect(screen.getByText("Routing policy")).toBeInTheDocument();
    expect(
      screen.getByRole("combobox", { name: "Routing policy" }),
    ).toHaveTextContent("Normal");
  });

  it("renders re-authenticate action for re-auth required accounts", () => {
    const onReauth = vi.fn();
    const account = createAccountSummary({ status: "reauth_required" });

    render(
      <AccountActions
        account={account}
        busy={false}
        onPause={vi.fn()}
        onResume={vi.fn()}
        onProbe={vi.fn()}
        onDelete={vi.fn()}
        onReauth={onReauth}
        onExportAuth={vi.fn()}
        onResetCredit={vi.fn()}
        onSecurityWorkAuthorizedChange={vi.fn()}
        onLimitWarmupChange={vi.fn()}
        onRoutingPolicyChange={vi.fn()}
        onSequentialDrainPriorityChange={vi.fn()}
      />,
    );

    expect(
      screen.getByRole("button", { name: "Re-authenticate" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Pause" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("combobox", { name: "Routing policy" }),
    ).not.toBeInTheDocument();
  });

  it("does not offer resume for re-auth required accounts", () => {
    // The reactivate endpoint refuses this status, so a resume control here
    // would only ever produce a conflict.
    const account = createAccountSummary({ status: "reauth_required" });

    render(
      <AccountActions
        account={account}
        busy={false}
        onPause={vi.fn()}
        onResume={vi.fn()}
        onProbe={vi.fn()}
        onDelete={vi.fn()}
        onReauth={vi.fn()}
        onExportAuth={vi.fn()}
        onResetCredit={vi.fn()}
        onSecurityWorkAuthorizedChange={vi.fn()}
        onLimitWarmupChange={vi.fn()}
        onRoutingPolicyChange={vi.fn()}
        onSequentialDrainPriorityChange={vi.fn()}
      />,
    );

    expect(screen.queryByRole("button", { name: "Resume" })).not.toBeInTheDocument();
  });

  it("resumes a deactivated account alongside re-authentication", async () => {
    const user = userEvent.setup();
    const onResume = vi.fn();
    const account = createAccountSummary({
      accountId: "acc_deactivated",
      status: "deactivated",
    });

    render(
      <AccountActions
        account={account}
        busy={false}
        onPause={vi.fn()}
        onResume={onResume}
        onProbe={vi.fn()}
        onDelete={vi.fn()}
        onReauth={vi.fn()}
        onExportAuth={vi.fn()}
        onResetCredit={vi.fn()}
        onSecurityWorkAuthorizedChange={vi.fn()}
        onLimitWarmupChange={vi.fn()}
        onRoutingPolicyChange={vi.fn()}
        onSequentialDrainPriorityChange={vi.fn()}
      />,
    );

    // Both recoveries stay available: resume clears a stale deactivation,
    // re-authentication replaces credentials that are actually gone.
    expect(
      screen.getByRole("button", { name: "Re-authenticate" }),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Resume" }));
    expect(onResume).toHaveBeenCalledWith("acc_deactivated");
  });

  it("fires the per-account probe callback for active accounts", async () => {
    const user = userEvent.setup();
    const account = createAccountSummary();
    const onProbe = vi.fn();

    render(
      <AccountActions
        account={account}
        busy={false}
        onPause={vi.fn()}
        onResume={vi.fn()}
        onProbe={onProbe}
        onDelete={vi.fn()}
        onReauth={vi.fn()}
        onExportAuth={vi.fn()}
        onResetCredit={vi.fn()}
        onSecurityWorkAuthorizedChange={vi.fn()}
        onLimitWarmupChange={vi.fn()}
        onRoutingPolicyChange={vi.fn()}
        onSequentialDrainPriorityChange={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Force probe" }));

    expect(onProbe).toHaveBeenCalledWith(account.accountId);
    expect(onProbe).toHaveBeenCalledTimes(1);
  });

  it.each(["paused", "deactivated"] as const)(
    "disables force probe for %s accounts",
    async (status) => {
      const user = userEvent.setup();
      const account = createAccountSummary({ status });
      const onProbe = vi.fn();

      render(
        <AccountActions
          account={account}
          busy={false}
          onPause={vi.fn()}
          onResume={vi.fn()}
          onProbe={onProbe}
          onDelete={vi.fn()}
          onReauth={vi.fn()}
          onExportAuth={vi.fn()}
          onResetCredit={vi.fn()}
          onSecurityWorkAuthorizedChange={vi.fn()}
          onLimitWarmupChange={vi.fn()}
          onRoutingPolicyChange={vi.fn()}
          onSequentialDrainPriorityChange={vi.fn()}
        />,
      );

      const button = screen.getByRole("button", { name: "Force probe" });
      expect(button).toBeDisabled();

      await user.click(button);

      expect(onProbe).not.toHaveBeenCalled();
    },
  );

  it("disables force probe in read-only mode", async () => {
    const user = userEvent.setup();
    const account = createAccountSummary();
    const onProbe = vi.fn();

    render(
      <AccountActions
        account={account}
        busy={false}
        readOnly
        onPause={vi.fn()}
        onResume={vi.fn()}
        onProbe={onProbe}
        onDelete={vi.fn()}
        onReauth={vi.fn()}
        onExportAuth={vi.fn()}
        onResetCredit={vi.fn()}
        onSecurityWorkAuthorizedChange={vi.fn()}
        onLimitWarmupChange={vi.fn()}
        onRoutingPolicyChange={vi.fn()}
        onSequentialDrainPriorityChange={vi.fn()}
      />,
    );

    const button = screen.getByRole("button", { name: "Force probe" });
    expect(button).toBeDisabled();

    await user.click(button);

    expect(onProbe).not.toHaveBeenCalled();
  });

  it("shows reset action when reset credits are available", async () => {
    const user = userEvent.setup();
    const onResetCredit = vi.fn();
    const account = createAccountSummary({
      availableResetCredits: 3,
      resetCreditNearestExpiresAt: "2026-01-03T12:00:00.000Z",
    });

    render(
      <AccountActions
        account={account}
        busy={false}
        onPause={vi.fn()}
        onResume={vi.fn()}
        onProbe={vi.fn()}
        onDelete={vi.fn()}
        onReauth={vi.fn()}
        onExportAuth={vi.fn()}
        onResetCredit={onResetCredit}
        onSecurityWorkAuthorizedChange={vi.fn()}
        onLimitWarmupChange={vi.fn()}
        onRoutingPolicyChange={vi.fn()}
        onSequentialDrainPriorityChange={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Reset (3)" }));

    expect(onResetCredit).toHaveBeenCalledWith(account.accountId);
  });

  it("hides the reset action expiry label when disabled by settings", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-01-01T12:00:00.000Z"));
    try {
      const account = createAccountSummary({
        availableResetCredits: 3,
        resetCreditNearestExpiresAt: "2026-01-01T14:00:00.000Z",
      });

      render(
        <AccountActions
          account={account}
          busy={false}
          onPause={vi.fn()}
          onResume={vi.fn()}
          onProbe={vi.fn()}
          onDelete={vi.fn()}
          onReauth={vi.fn()}
          onExportAuth={vi.fn()}
          onResetCredit={vi.fn()}
          showResetCreditExpiryBadge={false}
          onSecurityWorkAuthorizedChange={vi.fn()}
          onLimitWarmupChange={vi.fn()}
          onRoutingPolicyChange={vi.fn()}
          onSequentialDrainPriorityChange={vi.fn()}
        />,
      );

      expect(screen.getByRole("button", { name: "Reset (3)" })).toBeInTheDocument();
      expect(screen.queryByText("2h")).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it.each(["paused", "deactivated", "reauth_required"] as const)(
    "disables reset action for %s accounts",
    async (status) => {
      const user = userEvent.setup();
      const onResetCredit = vi.fn();
      const account = createAccountSummary({
        status,
        availableResetCredits: 2,
        resetCreditNearestExpiresAt: "2026-01-03T12:00:00.000Z",
      });

      render(
        <AccountActions
          account={account}
          busy={false}
          onPause={vi.fn()}
          onResume={vi.fn()}
          onProbe={vi.fn()}
          onDelete={vi.fn()}
          onReauth={vi.fn()}
          onExportAuth={vi.fn()}
          onResetCredit={onResetCredit}
          onSecurityWorkAuthorizedChange={vi.fn()}
          onLimitWarmupChange={vi.fn()}
          onRoutingPolicyChange={vi.fn()}
          onSequentialDrainPriorityChange={vi.fn()}
        />,
      );

      const button = screen.getByRole("button", { name: "Reset (2)" });
      expect(button).toBeDisabled();
      await user.click(button);
      expect(onResetCredit).not.toHaveBeenCalled();
    },
  );

  it("hides reset action when no reset credits are available", () => {
    const account = createAccountSummary({
      availableResetCredits: 0,
      resetCreditNearestExpiresAt: null,
    });

    render(
      <AccountActions
        account={account}
        busy={false}
        onPause={vi.fn()}
        onResume={vi.fn()}
        onProbe={vi.fn()}
        onDelete={vi.fn()}
        onReauth={vi.fn()}
        onExportAuth={vi.fn()}
        onResetCredit={vi.fn()}
        onSecurityWorkAuthorizedChange={vi.fn()}
        onLimitWarmupChange={vi.fn()}
        onRoutingPolicyChange={vi.fn()}
        onSequentialDrainPriorityChange={vi.fn()}
      />,
    );

    expect(screen.queryByRole("button", { name: /Reset \(/ })).not.toBeInTheDocument();
  });

  it("renders the stored sequential drain priority", () => {
    const account = createAccountSummary({ sequentialDrainPriority: 7 });

    render(
      <AccountActions
        account={account}
        busy={false}
        onPause={vi.fn()}
        onResume={vi.fn()}
        onProbe={vi.fn()}
        onDelete={vi.fn()}
        onReauth={vi.fn()}
        onExportAuth={vi.fn()}
        onResetCredit={vi.fn()}
        onSecurityWorkAuthorizedChange={vi.fn()}
        onLimitWarmupChange={vi.fn()}
        onRoutingPolicyChange={vi.fn()}
        onSequentialDrainPriorityChange={vi.fn()}
      />,
    );

    expect(screen.getByText("Sequential drain priority")).toBeInTheDocument();
    expect(
      screen.getByRole("spinbutton", { name: "Sequential drain priority" }),
    ).toHaveValue(7);
  });

  it("hides the priority editor when the strategy does not apply", () => {
    const account = createAccountSummary({ sequentialDrainPriority: 7 });

    render(
      <AccountActions
        account={account}
        busy={false}
        onPause={vi.fn()}
        onResume={vi.fn()}
        onProbe={vi.fn()}
        onDelete={vi.fn()}
        onReauth={vi.fn()}
        onExportAuth={vi.fn()}
        onResetCredit={vi.fn()}
        onSecurityWorkAuthorizedChange={vi.fn()}
        onLimitWarmupChange={vi.fn()}
        onRoutingPolicyChange={vi.fn()}
        onSequentialDrainPriorityChange={vi.fn()}
        drainPriorityApplies={false}
      />,
    );

    expect(screen.queryByText("Sequential drain priority")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("spinbutton", { name: "Sequential drain priority" }),
    ).not.toBeInTheDocument();
    // The routing-policy selector stays: it applies to non-drain strategies.
    expect(screen.getByText("Routing policy")).toBeInTheDocument();
  });

  it("commits an edited sequential drain priority on blur", async () => {
    const user = userEvent.setup();
    const onSequentialDrainPriorityChange = vi.fn();
    const account = createAccountSummary({ sequentialDrainPriority: 7 });

    render(
      <AccountActions
        account={account}
        busy={false}
        onPause={vi.fn()}
        onResume={vi.fn()}
        onProbe={vi.fn()}
        onDelete={vi.fn()}
        onReauth={vi.fn()}
        onExportAuth={vi.fn()}
        onResetCredit={vi.fn()}
        onSecurityWorkAuthorizedChange={vi.fn()}
        onLimitWarmupChange={vi.fn()}
        onRoutingPolicyChange={vi.fn()}
        onSequentialDrainPriorityChange={onSequentialDrainPriorityChange}
      />,
    );

    const input = screen.getByRole("spinbutton", { name: "Sequential drain priority" });
    await user.clear(input);
    await user.type(input, "12");
    await user.tab();

    expect(onSequentialDrainPriorityChange).toHaveBeenCalledTimes(1);
    expect(onSequentialDrainPriorityChange).toHaveBeenCalledWith(account.accountId, 12);
  });

  it("commits the sequential drain priority on Enter instead of on every keystroke", async () => {
    const user = userEvent.setup();
    const onSequentialDrainPriorityChange = vi.fn();
    const account = createAccountSummary({ sequentialDrainPriority: 7 });

    render(
      <AccountActions
        account={account}
        busy={false}
        onPause={vi.fn()}
        onResume={vi.fn()}
        onProbe={vi.fn()}
        onDelete={vi.fn()}
        onReauth={vi.fn()}
        onExportAuth={vi.fn()}
        onResetCredit={vi.fn()}
        onSecurityWorkAuthorizedChange={vi.fn()}
        onLimitWarmupChange={vi.fn()}
        onRoutingPolicyChange={vi.fn()}
        onSequentialDrainPriorityChange={onSequentialDrainPriorityChange}
      />,
    );

    const input = screen.getByRole("spinbutton", { name: "Sequential drain priority" });
    await user.clear(input);
    await user.type(input, "3{Enter}");

    expect(onSequentialDrainPriorityChange).toHaveBeenCalledTimes(1);
    expect(onSequentialDrainPriorityChange).toHaveBeenCalledWith(account.accountId, 3);
  });

  it("clears the sequential drain priority when the input is emptied", async () => {
    const user = userEvent.setup();
    const onSequentialDrainPriorityChange = vi.fn();
    const account = createAccountSummary({ sequentialDrainPriority: 7 });

    render(
      <AccountActions
        account={account}
        busy={false}
        onPause={vi.fn()}
        onResume={vi.fn()}
        onProbe={vi.fn()}
        onDelete={vi.fn()}
        onReauth={vi.fn()}
        onExportAuth={vi.fn()}
        onResetCredit={vi.fn()}
        onSecurityWorkAuthorizedChange={vi.fn()}
        onLimitWarmupChange={vi.fn()}
        onRoutingPolicyChange={vi.fn()}
        onSequentialDrainPriorityChange={onSequentialDrainPriorityChange}
      />,
    );

    const input = screen.getByRole("spinbutton", { name: "Sequential drain priority" });
    await user.clear(input);
    await user.tab();

    expect(onSequentialDrainPriorityChange).toHaveBeenCalledWith(account.accountId, null);
  });

  it("does not write the sequential drain priority when the value is untouched", async () => {
    const user = userEvent.setup();
    const onSequentialDrainPriorityChange = vi.fn();
    const account = createAccountSummary({ sequentialDrainPriority: 7 });

    render(
      <AccountActions
        account={account}
        busy={false}
        onPause={vi.fn()}
        onResume={vi.fn()}
        onProbe={vi.fn()}
        onDelete={vi.fn()}
        onReauth={vi.fn()}
        onExportAuth={vi.fn()}
        onResetCredit={vi.fn()}
        onSecurityWorkAuthorizedChange={vi.fn()}
        onLimitWarmupChange={vi.fn()}
        onRoutingPolicyChange={vi.fn()}
        onSequentialDrainPriorityChange={onSequentialDrainPriorityChange}
      />,
    );

    const input = screen.getByRole("spinbutton", { name: "Sequential drain priority" });
    await user.click(input);
    await user.tab();

    expect(onSequentialDrainPriorityChange).not.toHaveBeenCalled();
  });

  it.each([
    { draft: "1.5", reason: "non-integer" },
    { draft: "9999999999", reason: "out-of-int32-range" },
  ])("refuses a $reason sequential drain priority without committing", async ({ draft }) => {
    const user = userEvent.setup();
    const onSequentialDrainPriorityChange = vi.fn();
    const account = createAccountSummary({ sequentialDrainPriority: 7 });

    render(
      <AccountActions
        account={account}
        busy={false}
        onPause={vi.fn()}
        onResume={vi.fn()}
        onProbe={vi.fn()}
        onDelete={vi.fn()}
        onReauth={vi.fn()}
        onExportAuth={vi.fn()}
        onResetCredit={vi.fn()}
        onSecurityWorkAuthorizedChange={vi.fn()}
        onLimitWarmupChange={vi.fn()}
        onRoutingPolicyChange={vi.fn()}
        onSequentialDrainPriorityChange={onSequentialDrainPriorityChange}
      />,
    );

    const input = screen.getByRole("spinbutton", { name: "Sequential drain priority" });
    await user.clear(input);
    await user.type(input, draft);
    await user.tab();

    expect(onSequentialDrainPriorityChange).not.toHaveBeenCalled();
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(
      screen.getByText(
        "Enter an integer from -2147483648 to 2147483647, or leave the field empty to clear the priority.",
      ),
    ).toBeInTheDocument();
  });

  it("disables the sequential drain priority input while busy", async () => {
    const user = userEvent.setup();
    const onSequentialDrainPriorityChange = vi.fn();
    const account = createAccountSummary({ sequentialDrainPriority: 7 });

    render(
      <AccountActions
        account={account}
        busy
        onPause={vi.fn()}
        onResume={vi.fn()}
        onProbe={vi.fn()}
        onDelete={vi.fn()}
        onReauth={vi.fn()}
        onExportAuth={vi.fn()}
        onResetCredit={vi.fn()}
        onSecurityWorkAuthorizedChange={vi.fn()}
        onLimitWarmupChange={vi.fn()}
        onRoutingPolicyChange={vi.fn()}
        onSequentialDrainPriorityChange={onSequentialDrainPriorityChange}
      />,
    );

    const input = screen.getByRole("spinbutton", { name: "Sequential drain priority" });
    expect(input).toBeDisabled();

    await user.click(input);
    await user.tab();

    expect(onSequentialDrainPriorityChange).not.toHaveBeenCalled();
  });
});
