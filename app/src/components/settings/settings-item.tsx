import type { ComponentProps } from "react";
import { Item } from "@/components/ui/item";
import { useSettingsLayout } from "./settings-layout-provider";

export function SettingsItem(props: ComponentProps<typeof Item>) {
  const { layout } = useSettingsLayout();
  return (
    <Item
      {...props}
      variant={layout === "floating" ? "muted" : props.variant}
    />
  );
}
