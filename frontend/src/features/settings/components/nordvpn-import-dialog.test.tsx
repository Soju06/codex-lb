import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { NordVpnImportDialog } from "@/features/settings/components/nordvpn-import-dialog";
import { server } from "@/test/mocks/server";
import { renderWithProviders } from "@/test/utils";

const TEST_USERNAME = ["svc", "user"].join("-");
const TEST_SECRET = ["svc", "pass"].join("-");

const toastMocks = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
}));

vi.mock("sonner", () => ({
  toast: toastMocks,
}));

const CATALOG = {
  countries: [
    {
      code: "NL",
      name: "Netherlands",
      serverCount: 1,
      servers: [
        {
          id: "201",
          name: "NL 201",
          server: "nl201",
          hostname: "nl201.nordvpn.com",
          proxyHost: "nl201.proxy.nordvpn.com",
          countryCode: "NL",
          country: "Netherlands",
          city: "Amsterdam",
          load: 7,
        },
      ],
    },
    {
      code: "US",
      name: "United States",
      serverCount: 2,
      servers: [
        {
          id: "102",
          name: "US 102",
          server: "us102",
          hostname: "us102.nordvpn.com",
          proxyHost: "us102.proxy.nordvpn.com",
          countryCode: "US",
          country: "United States",
          city: "New York",
          load: 12,
        },
        {
          id: "101",
          name: "US 101",
          server: "us101",
          hostname: "us101.nordvpn.com",
          proxyHost: "us101.proxy.nordvpn.com",
          countryCode: "US",
          country: "United States",
          city: "New York",
          load: 30,
        },
      ],
    },
  ],
  totalServers: 3,
};

function renderDialog(overrides: Partial<Parameters<typeof NordVpnImportDialog>[0]> = {}) {
  const props = {
    open: true,
    busy: false,
    onOpenChange: vi.fn(),
    onImported: vi.fn(),
    ...overrides,
  };
  const result = renderWithProviders(<NordVpnImportDialog {...props} />);
  return { ...result, props };
}

let languageSpy: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  languageSpy = vi.spyOn(window.navigator, "language", "get").mockReturnValue("en-US");
  toastMocks.success.mockReset();
  toastMocks.error.mockReset();
});

afterEach(() => {
  languageSpy.mockRestore();
});

describe("NordVpnImportDialog", () => {
  it("detects saved credentials, lists servers, tests a selected server and imports a pool", async () => {
    const user = userEvent.setup();
    let testPayload: unknown = null;
    let importPayload: unknown = null;
    server.use(
      http.get("/api/settings/upstream-proxy/nordvpn/detection", () =>
        HttpResponse.json({ credentialsSource: "saved", proxyScheme: "https", proxyPort: 89 }),
      ),
      http.get("/api/settings/upstream-proxy/nordvpn/catalog", () => HttpResponse.json(CATALOG)),
      http.post("/api/settings/upstream-proxy/nordvpn/test", async ({ request }) => {
        testPayload = await request.json();
        return HttpResponse.json({ server: "us101", ip: "203.0.113.10", elapsedMs: 24 });
      }),
      http.post("/api/settings/upstream-proxy/nordvpn/import", async ({ request }) => {
        importPayload = await request.json();
        return HttpResponse.json({
          imported: [
            {
              id: "ep_nordvpn_1",
              name: "NordVPN us101",
              scheme: "https",
              host: "us101.proxy.nordvpn.com",
              port: 89,
              username: "saved-user",
              isActive: true,
              plaintextCredentials: false,
            },
          ],
          skippedCount: 0,
          poolId: "pool_nordvpn_1",
        });
      }),
    );
    const { props } = renderDialog();

    const dialog = await screen.findByRole("dialog", { name: "Import NordVPN servers" });
    expect(await screen.findByText("Saved credentials found on an existing NordVPN endpoint.")).toBeInTheDocument();
    expect(await screen.findByText("2 countries · 3 servers")).toBeInTheDocument();
    expect(await screen.findByText("us101")).toBeInTheDocument();
    expect(screen.queryByText("nl201")).not.toBeInTheDocument();
    expect(screen.getByText("0 selected")).toBeInTheDocument();

    await user.click(screen.getByRole("checkbox", { name: "Select us101" }));
    expect(screen.getByText("1 selected")).toBeInTheDocument();

    await user.type(screen.getByLabelText("Search servers"), "101");
    expect(screen.getByRole("checkbox", { name: "Select us101" })).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: "Select us102" })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Test connection" }));
    expect(await screen.findByText("Connection ok · exit IP 203.0.113.10 · us101 · 24ms")).toBeInTheDocument();
    expect(testPayload).toEqual({
      username: null,
      password: null,
      proxyHost: "us101.proxy.nordvpn.com",
    });

    const poolName = screen.getByLabelText("Pool name");
    await user.clear(poolName);
    await user.type(poolName, "US NordVPN");
    await user.click(screen.getByRole("button", { name: "Import selected" }));

    await waitFor(() => {
      expect(importPayload).toEqual({
        username: null,
        password: null,
        servers: [
          {
            proxyHost: "us101.proxy.nordvpn.com",
            countryCode: "US",
            city: "New York",
          },
        ],
        poolName: "US NordVPN",
      });
      expect(toastMocks.success).toHaveBeenCalledWith(
        "Imported 1 NordVPN endpoint(s). Created pool “US NordVPN”.",
      );
      expect(props.onImported).toHaveBeenCalledTimes(1);
      expect(props.onOpenChange).toHaveBeenCalledWith(false);
    });
    expect(dialog).toBeInTheDocument();
  });

  it("requires both service credentials when none are saved and sends typed credentials", async () => {
    const user = userEvent.setup();
    let testPayload: unknown = null;
    let importPayload: unknown = null;
    server.use(
      http.get("/api/settings/upstream-proxy/nordvpn/detection", () =>
        HttpResponse.json({ credentialsSource: "none", proxyScheme: "https", proxyPort: 89 }),
      ),
      http.get("/api/settings/upstream-proxy/nordvpn/catalog", () => HttpResponse.json(CATALOG)),
      http.post("/api/settings/upstream-proxy/nordvpn/test", async ({ request }) => {
        testPayload = await request.json();
        return HttpResponse.json({ server: "us102", ip: "203.0.113.11", elapsedMs: 18 });
      }),
      http.post("/api/settings/upstream-proxy/nordvpn/import", async ({ request }) => {
        importPayload = await request.json();
        return HttpResponse.json({
          imported: [
            {
              id: "ep_nordvpn_1",
              name: "NordVPN us102",
              scheme: "https",
              host: "us102.proxy.nordvpn.com",
              port: 89,
              username: TEST_USERNAME,
              isActive: true,
              plaintextCredentials: false,
            },
          ],
          skippedCount: 0,
          poolId: null,
        });
      }),
    );
    renderDialog();

    expect(
      await screen.findByText("Enter your NordVPN service credentials to test and import servers."),
    ).toBeInTheDocument();
    await user.click(await screen.findByRole("checkbox", { name: "Select us102" }));
    expect(screen.getByRole("button", { name: "Test connection" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Import selected" })).toBeDisabled();

    await user.type(screen.getByLabelText("Service username"), TEST_USERNAME);
    expect(
      screen.getByText(
        "Enter both the service username and password, or leave both blank to use saved credentials.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Test connection" })).toBeDisabled();

    await user.type(screen.getByLabelText("Service password"), TEST_SECRET);
    expect(screen.getByRole("button", { name: "Test connection" })).toBeEnabled();
    await user.click(screen.getByRole("button", { name: "Test connection" }));
    expect(await screen.findByText("Connection ok · exit IP 203.0.113.11 · us102 · 18ms")).toBeInTheDocument();
    expect(testPayload).toEqual({
      username: TEST_USERNAME,
      password: TEST_SECRET,
      proxyHost: "us102.proxy.nordvpn.com",
    });

    await user.type(screen.getByLabelText("Service username"), "x");
    expect(screen.queryByText("Connection ok · exit IP 203.0.113.11 · us102 · 18ms")).not.toBeInTheDocument();
    await user.clear(screen.getByLabelText("Service username"));
    await user.type(screen.getByLabelText("Service username"), TEST_USERNAME);

    await user.click(screen.getByRole("checkbox", { name: "Create a pool from imported endpoints" }));
    expect(screen.queryByLabelText("Pool name")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Import selected" }));

    await waitFor(() => {
      expect(importPayload).toEqual({
        username: TEST_USERNAME,
        password: TEST_SECRET,
        servers: [
          {
            proxyHost: "us102.proxy.nordvpn.com",
            countryCode: "US",
            city: "New York",
          },
        ],
        poolName: null,
      });
      expect(toastMocks.success).toHaveBeenCalledWith("Imported 1 NordVPN endpoint(s).");
    });
  });

  it("maps proxy auth errors, retries a failed catalog request, and reports an all-skipped import", async () => {
    const user = userEvent.setup();
    let catalogRequests = 0;
    server.use(
      http.get("/api/settings/upstream-proxy/nordvpn/detection", () =>
        HttpResponse.json({ credentialsSource: "saved", proxyScheme: "https", proxyPort: 89 }),
      ),
      http.get("/api/settings/upstream-proxy/nordvpn/catalog", () => {
        catalogRequests += 1;
        if (catalogRequests === 1) {
          return HttpResponse.json(
            { error: { code: "nordvpn_catalog_unavailable", message: "unavailable" } },
            { status: 502 },
          );
        }
        return HttpResponse.json(CATALOG);
      }),
      http.post("/api/settings/upstream-proxy/nordvpn/test", () =>
        HttpResponse.json(
          { error: { code: "nordvpn_proxy_auth_failed", message: "rejected" } },
          { status: 502 },
        ),
      ),
      http.post("/api/settings/upstream-proxy/nordvpn/import", () =>
        HttpResponse.json({ imported: [], skippedCount: 1, poolId: null }),
      ),
    );
    const { props } = renderDialog();

    expect(
      await screen.findByText("Could not load the NordVPN server list. Check the server's connection and try again."),
    ).toBeInTheDocument();
    expect(catalogRequests).toBe(1);

    await user.click(screen.getByRole("button", { name: "Try again" }));
    await user.click(await screen.findByRole("checkbox", { name: "Select us101" }));
    await user.click(screen.getByRole("button", { name: "Test connection" }));
    expect(
      await screen.findByText(
        "NordVPN rejected those service credentials. Check them in your NordVPN account and try again.",
      ),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Import selected" }));
    expect(
      await screen.findByText("No endpoints imported. 1 selected servers are already configured."),
    ).toBeInTheDocument();
    expect(props.onImported).toHaveBeenCalledTimes(1);
    expect(props.onOpenChange).not.toHaveBeenCalled();

    const poolName = screen.getByLabelText("Pool name");
    await user.clear(poolName);
    expect(screen.getByText("Enter a pool name, or turn off pool creation.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Import selected" })).toBeDisabled();
  });
});
