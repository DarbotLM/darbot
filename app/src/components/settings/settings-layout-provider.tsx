import { createContext, type ReactNode, useContext, useState } from "react";
import {
  applySettingsLayout,
  parseStoredSettingsLayout,
  SETTINGS_LAYOUT_STORAGE_KEY,
  type SettingsLayout,
} from "@/lib/settings-layout";

const SettingsLayoutContext = createContext<{
  layout: SettingsLayout;
  setLayout: (layout: SettingsLayout) => void;
} | null>(null);

export const SettingsOriginContext = createContext<{
  href: string;
  index: number | null;
}>({ href: "/", index: null });
export const SettingsOpenContext = createContext(false);

export function SettingsLayoutProvider({ children }: { children: ReactNode }) {
  const [layout, setLayoutState] = useState(() => {
    try {
      return parseStoredSettingsLayout(
        localStorage.getItem(SETTINGS_LAYOUT_STORAGE_KEY),
      );
    } catch {
      return "floating";
    }
  });
  const setLayout = (next: SettingsLayout) => {
    try {
      applySettingsLayout(next, {
        setStoredValue: (key, value) => localStorage.setItem(key, value),
      });
    } catch {
      // Storage may be unavailable; the current session can still use the selection.
    }
    setLayoutState(next);
  };
  return (
    <SettingsLayoutContext.Provider value={{ layout, setLayout }}>
      {children}
    </SettingsLayoutContext.Provider>
  );
}

export function useSettingsLayout() {
  const value = useContext(SettingsLayoutContext);
  if (!value) throw new Error("Missing SettingsLayoutProvider");
  return value;
}
