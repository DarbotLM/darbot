import { createFileRoute, Outlet, redirect } from "@tanstack/react-router";
import { useContext } from "react";
import { SettingsOpenContext } from "@/components/settings/settings-layout-provider";
import { currentUserQueryOptions, needsOnboarding } from "../lib/auth/queries";
import { CopilotProvider } from "../lib/copilot/provider";
import { AppHotkeys } from "../lib/hotkeys/app-hotkeys";

export const Route = createFileRoute("/_authed")({
  beforeLoad: async ({ context, location }) => {
    const user = await context.queryClient.ensureQueryData(
      currentUserQueryOptions(),
    );
    if (!user) {
      throw redirect({ to: "/sign" });
    }
    /*
     * Somebody who has not finished onboarding goes there and nowhere else. Here rather than in
     * `_app`, so admin and settings are behind the same gate; checked against the destination so
     * the onboarding route itself stays reachable.
     */
    if (needsOnboarding(user) && location.pathname !== "/onboarding") {
      throw redirect({ to: "/onboarding" });
    }
  },
  // Mounted INSIDE the authed boundary, not at the root: the runtime endpoint requires a session, so
  // a provider above the sign-in gate would open a run for a visitor who has not signed in yet.
  component: AuthedComponent,
});

function AuthedComponent() {
  const { background } = Route.useRouteContext();
  const settingsOpen = useContext(SettingsOpenContext);
  // The settings route is rendered over the background router, which already owns these effects.
  if (!background) return <Outlet />;
  return (
    <CopilotProvider>
      {!settingsOpen && <AppHotkeys />}
      <Outlet />
    </CopilotProvider>
  );
}
