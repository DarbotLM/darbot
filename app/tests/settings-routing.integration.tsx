import "./settings-routing.fixture";

import { afterAll, afterEach, expect, spyOn, test } from "bun:test";
import { GlobalRegistrator } from "@happy-dom/global-registrator";
import { QueryClient } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRouteWithContext,
  createRoute,
  createRouter,
  Link,
  Outlet,
  RouterProvider,
  useNavigate,
} from "@tanstack/react-router";
import {
  act,
  cleanup,
  fireEvent,
  render,
  waitFor,
} from "@testing-library/react";
import { useState } from "react";
import {
  SettingsLayoutProvider,
  useSettingsLayout,
} from "@/components/settings/settings-layout-provider";
import {
  Dialog,
  DialogContent,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import type { RouterContext } from "@/router-context";
import { SettingsRouteHost } from "@/routes/__root";
import { RouteComponent as SettingsRoute } from "@/routes/_authed/settings/route";

afterEach(() => {
  cleanup();
  localStorage.clear();
});
afterAll(() => GlobalRegistrator.unregister());

function Page() {
  const [text, setText] = useState("");
  const [pending, setPending] = useState(false);
  const navigate = useNavigate();
  return (
    <div>
      <label>
        Draft
        <input value={text} onChange={(event) => setText(event.target.value)} />
      </label>
      <Link to="/settings">Open settings</Link>
      <button
        onClick={async () => {
          setPending(true);
          await navigate({ to: "/settings" });
          setPending(false);
        }}
        type="button"
      >
        {pending ? "Opening settings" : "Open settings asynchronously"}
      </button>
      <Link to="/bot" search={{ agent: "chosen" }}>
        Other page
      </Link>
    </div>
  );
}

const root = createRootRouteWithContext<RouterContext>()({
  component: function Root() {
    const { background } = root.useRouteContext();
    return background ? (
      <Outlet />
    ) : (
      <SettingsLayoutProvider>
        <SettingsRouteHost />
      </SettingsLayoutProvider>
    );
  },
});
const home = createRoute({
  getParentRoute: () => root,
  path: "/",
  component: Page,
});
const bot = createRoute({
  getParentRoute: () => root,
  path: "/bot",
  validateSearch: (search: Record<string, unknown>) => ({
    agent: typeof search.agent === "string" ? search.agent : undefined,
  }),
  component: function Bot() {
    const { agent } = bot.useSearch();
    return (
      <div>
        Bot page <span>{agent}</span> <Link to="/">Home</Link>
      </div>
    );
  },
});
const settings = createRoute({
  getParentRoute: () => root,
  path: "/settings",
  component: SettingsRoute,
});
const general = createRoute({
  getParentRoute: () => settings,
  path: "/",
  component: function General() {
    const { layout, setLayout } = useSettingsLayout();
    return (
      <div>
        General content
        <button
          onClick={() =>
            setLayout(layout === "floating" ? "integrated" : "floating")
          }
          type="button"
        >
          Toggle layout
        </button>
        <Dialog>
          <DialogTrigger>Open nested</DialogTrigger>
          <DialogContent>
            <DialogTitle>Nested dialog</DialogTitle>
          </DialogContent>
        </Dialog>
      </div>
    );
  },
});
const accounts = createRoute({
  getParentRoute: () => settings,
  path: "/connected-accounts",
  component: () => (
    <div>
      Accounts content{" "}
      <Link to="/settings/connected-accounts/$key" params={{ key: "drive" }}>
        Drive
      </Link>
    </div>
  ),
});
const account = createRoute({
  getParentRoute: () => settings,
  path: "/connected-accounts/$key",
  component: () => <div>Account detail</div>,
});
const gallery = createRoute({
  getParentRoute: () => settings,
  path: "/components-gallery",
  component: () => <div>Gallery content</div>,
});
const tree = root.addChildren([
  home,
  bot,
  settings.addChildren([general, accounts, account, gallery]),
]);

function setup(initial = "/", initialEntries = [initial]) {
  const history = createMemoryHistory({ initialEntries });
  const router = createRouter({
    routeTree: tree,
    history,
    context: { queryClient: new QueryClient() },
  });
  return { ...render(<RouterProvider router={router} />), history };
}

test("keeps the originating page and draft mounted across nested settings, close, back and forward", async () => {
  const view = setup();
  const input = (await view.findByLabelText("Draft")) as HTMLInputElement;
  fireEvent.change(input, { target: { value: "kept" } });
  fireEvent.click(view.getByText("Other page"));
  await view.findByText("Bot page");
  expect(view.history.location.search).toBe("?agent=chosen");
  expect(view.getByText("chosen")).toBeTruthy();
  fireEvent.click(view.getByText("Home"));
  const draft = (await view.findByLabelText("Draft")) as HTMLInputElement;
  fireEvent.change(draft, { target: { value: "kept" } });
  fireEvent.click(view.getByText("Open settings"));
  await view.findByText("General content");
  fireEvent.click(view.getByRole("link", { name: "Connected accounts" }));
  await view.findByText("Accounts content");
  fireEvent.click(view.getByText("Drive"));
  await view.findByText("Account detail");
  expect(view.history.location.pathname).toBe(
    "/settings/connected-accounts/drive",
  );
  await act(async () => view.history.back());
  await view.findByText("Accounts content");
  await act(async () => view.history.forward());
  await view.findByText("Account detail");
  fireEvent.click(view.getByRole("button", { name: "Close settings" }));
  await waitFor(() => expect(view.history.location.pathname).toBe("/"));
  expect(view.getByLabelText("Draft")).toBe(draft);
  expect(draft.value).toBe("kept");
});

test("opens a deep link and preserves category navigation", async () => {
  const view = setup("/settings/connected-accounts/drive?connected=failed");
  await view.findByText("Account detail");
  expect(view.history.location.search).toBe("?connected=failed");
  fireEvent.click(view.getByRole("link", { name: "Components gallery" }));
  await view.findByText("Gallery content");
  expect(
    view
      .getByRole("link", { name: "Components gallery" })
      .getAttribute("aria-current"),
  ).toBe("page");
  fireEvent.click(view.getByRole("button", { name: "Close settings" }));
  await waitFor(() => expect(view.history.location.pathname).toBe("/"));
});

test("close returns to the origin history entry and forward reopens settings", async () => {
  const view = setup("/", ["/bot", "/"]);
  fireEvent.click(await view.findByText("Open settings"));
  await view.findByText("General content");
  fireEvent.click(view.getByRole("link", { name: "Connected accounts" }));
  await view.findByText("Accounts content");
  fireEvent.click(view.getByRole("button", { name: "Close settings" }));
  await waitFor(() => expect(view.history.location.pathname).toBe("/"));
  await act(async () => view.history.back());
  await view.findByText("Bot page");
  await act(async () => view.history.forward());
  await view.findByText("Open settings");
  await act(async () => view.history.forward());
  await view.findByText("General content");
});

test("background navigation to settings settles without unmounting the page", async () => {
  const view = setup();
  const draft = await view.findByLabelText("Draft");
  fireEvent.click(view.getByText("Open settings asynchronously"));
  await view.findByText("General content");
  await waitFor(() =>
    expect(view.getByText("Open settings asynchronously")).toBeTruthy(),
  );
  fireEvent.click(view.getByRole("button", { name: "Close settings" }));
  await waitFor(() => expect(view.history.location.pathname).toBe("/"));
  expect(view.getByLabelText("Draft")).toBe(draft);
});

test("moves focus into settings and restores it on close", async () => {
  const view = setup();
  const opener = await view.findByText("Open settings");
  opener.focus();
  fireEvent.click(opener);
  const dialog = await view.findByRole("dialog");
  await waitFor(() =>
    expect(dialog.contains(document.activeElement)).toBe(true),
  );
  fireEvent.click(view.getByRole("button", { name: "Close settings" }));
  await waitFor(() => expect(document.activeElement).toBe(opener));
});

test("closes on a backdrop click", async () => {
  const view = setup();
  fireEvent.click(await view.findByText("Open settings"));
  await view.findByRole("dialog");
  const backdrop = document.querySelector("[data-slot=dialog-overlay]");
  expect(backdrop).not.toBeNull();
  if (!backdrop) throw new Error("Missing backdrop");
  fireEvent.pointerDown(backdrop, { button: 0 });
  fireEvent.pointerUp(backdrop, { button: 0 });
  fireEvent.click(backdrop, { button: 0 });
  await waitFor(() => expect(view.history.location.pathname).toBe("/"));
});

test("switches layouts immediately and keeps category navigation", async () => {
  const view = setup();
  fireEvent.click(await view.findByText("Open settings"));
  await view.findByText("General content");
  fireEvent.click(view.getByText("Toggle layout"));
  await waitFor(() =>
    expect(localStorage.getItem("darbot-settings-layout")).toBe("integrated"),
  );
  expect(view.history.location.pathname).toBe("/settings");
  expect(view.queryByRole("dialog")).toBeNull();
  fireEvent.click(view.getByText("Toggle layout"));
  await view.findByRole("dialog");
  fireEvent.click(view.getByRole("link", { name: "Connected accounts" }));
  await view.findByText("Accounts content");
  expect(view.history.location.pathname).toBe("/settings/connected-accounts");
});

test("unavailable storage defaults to floating and still allows a session choice", () => {
  const get = spyOn(Storage.prototype, "getItem").mockImplementation(() => {
    throw new Error("storage denied");
  });

  const set = spyOn(Storage.prototype, "setItem").mockImplementation(() => {
    throw new Error("storage denied");
  });

  try {
    function Choice() {
      const { layout, setLayout } = useSettingsLayout();
      return (
        <button type="button" onClick={() => setLayout("integrated")}>
          {layout}
        </button>
      );
    }
    const view = render(
      <SettingsLayoutProvider>
        <Choice />
      </SettingsLayoutProvider>,
    );
    fireEvent.click(view.getByText("floating"));
    expect(view.getByText("integrated")).toBeTruthy();
  } finally {
    get.mockRestore();
    set.mockRestore();
  }
});

test("Escape closes a nested dialog before closing settings", async () => {
  const view = setup();
  fireEvent.click(await view.findByText("Open settings"));
  fireEvent.click(await view.findByText("Open nested"));
  await view.findByText("Nested dialog");
  fireEvent.keyDown(document, { key: "Escape" });
  await waitFor(() => expect(view.queryByText("Nested dialog")).toBeNull());
  expect(view.history.location.pathname).toBe("/settings");
  fireEvent.keyDown(document, { key: "Escape" });
  await waitFor(() => expect(view.history.location.pathname).toBe("/"));
}, 20000);
