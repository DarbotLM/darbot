import { IconX } from "@tabler/icons-react";
import {
  createFileRoute,
  Link,
  Outlet,
  useRouter,
  useRouterState,
} from "@tanstack/react-router";
import { useContext } from "react";
import { SidebarShell } from "@/components/layout/sidebar-shell";
import {
  SettingsOriginContext,
  useSettingsLayout,
} from "@/components/settings/settings-layout-provider";
import { ITEMS, SettingsSidebar } from "@/components/settings/settings-sidebar";
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogTitle,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";

export const Route = createFileRoute("/_authed/settings")({
  component: RouteComponent,
});

export function RouteComponent() {
  const { layout } = useSettingsLayout();
  if (layout === "floating") return <FloatingSettings />;
  return (
    <SidebarShell width="300px">
      <SettingsSidebar />
      <main className="flex-1">
        <Outlet />
      </main>
    </SidebarShell>
  );
}

export function FloatingSettings() {
  const router = useRouter();
  const origin = useContext(SettingsOriginContext);
  const pathname = useRouterState({
    select: (state) => state.location.pathname,
  });
  const active = ITEMS.find((item) => {
    const path = item.linkOptions.to;
    return (
      typeof path === "string" &&
      (item.exact
        ? pathname === path || pathname === `${path}/`
        : pathname === path || pathname.startsWith(`${path}/`))
    );
  });
  const close = () => {
    const currentIndex = router.history.location.state.__TSR_index;
    if (origin.index !== null && origin.index < currentIndex) {
      router.history.go(origin.index - currentIndex);
    } else {
      router.history.replace(origin.href);
    }
  };
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) close();
      }}
    >
      {/* A two-pane, route-backed modal intentionally differs from a configuration page. */}
      <DialogContent
        className="h-[min(720px,calc(100dvh-2rem))] max-h-none max-w-[1040px] flex-row gap-0 overflow-hidden p-0"
        showCloseButton={false}
      >
        <nav
          aria-label="Settings categories"
          className="w-36 shrink-0 overflow-y-auto border-r bg-muted/30 p-2 text-xs sm:w-56 sm:p-4 sm:text-sm"
        >
          <div className="mb-4 font-semibold">Settings</div>
          {ITEMS.map((item) => (
            <Link
              key={item.title}
              {...item.linkOptions}
              aria-current={active === item ? "page" : undefined}
              aria-label={item.title}
              className={`flex items-center gap-2 rounded-md p-2 hover:bg-muted ${active === item ? "bg-muted font-medium" : ""}`}
            >
              <item.icon className="size-4 shrink-0" />
              <span>{item.title}</span>
            </Link>
          ))}
        </nav>
        <DialogBody className="m-0 min-w-0 overflow-y-auto p-0">
          <div className="sticky top-0 z-10 flex items-center justify-between border-b bg-popover px-4 py-3">
            <DialogTitle>{active?.title ?? "Settings"}</DialogTitle>
            <Button
              aria-label="Close settings"
              onClick={close}
              size="icon-sm"
              variant="ghost"
            >
              <IconX />
            </Button>
          </div>
          <Outlet />
        </DialogBody>
      </DialogContent>
    </Dialog>
  );
}
