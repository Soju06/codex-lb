import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { createAccountSummary } from "@/test/mocks/factories";
import { AccountSubscriptionDialog } from "./account-subscription-dialog";

describe("AccountSubscriptionDialog", () => {
  it("saves both independent fields and cancels unsaved drafts", async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    render(<AccountSubscriptionDialog account={createAccountSummary({ subscriptionExpiresOn: "2026-12-15", sellerUrl: "https://example.com" })} onSave={onSave} />);
    await userEvent.click(screen.getByRole("button", { name: "Subscription" }));
    fireEvent.change(screen.getByLabelText("Valid through"), { target: { value: "" } });
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onSave).toHaveBeenCalledWith(expect.any(String), { subscriptionExpiresOn: null, sellerUrl: "https://example.com" }));
    await userEvent.click(screen.getByRole("button", { name: "Subscription" }));
    await userEvent.clear(screen.getByLabelText("Seller cabinet URL"));
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onSave).toHaveBeenCalledTimes(1);
  });

  it("retains a failed draft and displays validation errors", async () => {
    const onSave = vi.fn().mockRejectedValue(new Error("Save failed"));
    render(<AccountSubscriptionDialog account={createAccountSummary()} onSave={onSave} />);
    await userEvent.click(screen.getByRole("button", { name: "Subscription" }));
    fireEvent.change(screen.getByLabelText("Seller cabinet URL"), { target: { value: "javascript:alert(1)" } });
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(onSave).not.toHaveBeenCalled();
    expect(screen.getByRole("alert")).toBeVisible();
    fireEvent.change(screen.getByLabelText("Seller cabinet URL"), { target: { value: "https://example.com" } });
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Save failed")).toBeVisible();
    expect(screen.getByLabelText("Seller cabinet URL")).toHaveValue("https://example.com");
  });

  it("prevents editing for read-only viewers", () => {
    render(<AccountSubscriptionDialog account={createAccountSummary()} onSave={vi.fn()} readOnly />);
    expect(screen.getByRole("button", { name: "Subscription" })).toBeDisabled();
  });

  it("does not apply a late save to a remounted editor for another account", async () => {
    let finish!: () => void;
    const onSave = vi.fn(() => new Promise<void>((resolve) => { finish = resolve; }));
    const first = createAccountSummary();
    const second = createAccountSummary({ accountId: "acc_secondary" });
    const view = render(<AccountSubscriptionDialog key={first.accountId} account={first} onSave={onSave} />);
    await userEvent.click(screen.getByRole("button", { name: "Subscription" }));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    view.rerender(<AccountSubscriptionDialog key={second.accountId} account={second} onSave={onSave} busy />);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Subscription" })).toBeDisabled();
    view.rerender(<AccountSubscriptionDialog key={first.accountId} account={first} onSave={onSave} busy />);
    expect(screen.getByRole("button", { name: "Subscription" })).toBeDisabled();
    await act(async () => finish());
    expect(onSave).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });
});
