import { fireEvent, screen, waitFor } from "@testing-library/react";
import { HttpResponse, http } from "msw";
import { server } from "@/test/mocks/server";
import { createDefaultAccounts } from "@/test/mocks/factories";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";

import App from "@/App";
import { renderWithProviders } from "@/test/utils";

describe("accounts flow integration", () => {
  it("saves subscription metadata and reloads the matching seller link", async () => {
    const accounts = createDefaultAccounts();
    server.use(
      http.get("/api/accounts", () => HttpResponse.json({ accounts })),
      http.put("/api/accounts/:id/subscription", async ({ params, request }) => {
        const payload = await request.json() as { subscriptionExpiresOn: string | null; sellerUrl: string | null };
        const account = accounts.find((a) => a.accountId === params.id)!;
        Object.assign(account, payload);
        return HttpResponse.json({ accountId: account.accountId, ...payload });
      }),
    );
    window.history.pushState({}, "", "/accounts");
    const view = renderWithProviders(<App />);
    await userEvent.click(await screen.findByRole("button", { name: "Subscription" }));
    fireEvent.change(screen.getByLabelText("Valid through"), { target: { value: "2026-12-15" } });
    await userEvent.type(screen.getByLabelText("Seller cabinet URL"), "https://example.com/cabinet/primary");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(await screen.findAllByRole("link", { name: "Open seller cabinet" })).toHaveLength(2);
    view.unmount();
    renderWithProviders(<App />);
    const links = await screen.findAllByRole("link", { name: "Open seller cabinet" });
    expect(links[0]).toHaveAttribute("href", "https://example.com/cabinet/primary");
    expect(accounts[1].sellerUrl).toBeUndefined();
  });
  it("supports account selection and pause/resume actions", async () => {
    const user = userEvent.setup({ delay: null });

    window.history.pushState({}, "", "/accounts");
    renderWithProviders(<App />);

    expect(await screen.findByRole("heading", { name: "Accounts" })).toBeInTheDocument();
    expect((await screen.findAllByText("primary@example.com")).length).toBeGreaterThan(0);
    expect(screen.getByText("secondary@example.com")).toBeInTheDocument();

    await user.click(screen.getByText("secondary@example.com"));
    expect(await screen.findByText("Token Status")).toBeInTheDocument();

    const resumeButton = screen.queryByRole("button", { name: "Resume" });
    if (resumeButton) {
      await user.click(resumeButton);
      await waitFor(() => {
        expect(screen.getByRole("button", { name: "Pause" })).toBeInTheDocument();
      });
    } else {
      await user.click(screen.getByRole("button", { name: "Pause" }));
      await waitFor(() => {
        expect(screen.getByRole("button", { name: "Resume" })).toBeInTheDocument();
      });
    }
  });

  it("lets operators set, search, and clear an account alias", async () => {
    const user = userEvent.setup({ delay: null });

    window.history.pushState({}, "", "/accounts");
    renderWithProviders(<App />);

    expect(await screen.findByRole("heading", { name: "Accounts" })).toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: "Edit alias" }));
    const aliasInput = await screen.findByLabelText("Account alias");
    await user.clear(aliasInput);
    await user.type(aliasInput, "Personal Plus");
    await user.click(screen.getByRole("button", { name: "Save alias" }));

    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "Personal Plus" })).toBeInTheDocument();
    });

    await user.type(screen.getByPlaceholderText("Search accounts..."), "personal");
    expect(screen.getAllByText("Personal Plus").length).toBeGreaterThan(0);
    expect(screen.queryByText("secondary@example.com")).not.toBeInTheDocument();

    await user.click(await screen.findByRole("button", { name: "Edit alias" }));
    const aliasInputToClear = await screen.findByLabelText("Account alias");
    await user.clear(aliasInputToClear);
    await user.click(screen.getByRole("button", { name: "Save alias" }));
    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "primary@example.com" })).toBeInTheDocument();
    });
  });
});
