import { AlertTriangle, Bell, Info, Shield } from "lucide-react";

export type CalloutVariant = "caution" | "note" | "reminder" | "safety";

export const CALLOUT_CONFIG: Record<
    CalloutVariant,
    { label: string; icon: React.ComponentType<{ className?: string }>; cls: string }
> = {
    caution: { label: "Caution", icon: AlertTriangle, cls: "border-warning/40 bg-warning/10" },
    note: { label: "Note", icon: Info, cls: "border-info/40 bg-info/10" },
    // Neutral: the icon and label carry it, and the other three kept their hues.
    reminder: { label: "Reminder", icon: Bell, cls: "border-border bg-muted/50" },
    safety: { label: "Safety", icon: Shield, cls: "border-destructive/40 bg-destructive/10" },
};
