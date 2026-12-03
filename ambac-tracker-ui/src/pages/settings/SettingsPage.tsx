import { useState } from "react";
import { Link } from "@tanstack/react-router";
import { api } from "@/lib/api/generated";
import { useTenantContext } from "@/components/tenant-provider";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Skeleton } from "@/components/ui/skeleton";
import { Button } from "@/components/ui/button";
import {
    AlertDialog,
    AlertDialogAction,
    AlertDialogCancel,
    AlertDialogContent,
    AlertDialogDescription,
    AlertDialogFooter,
    AlertDialogHeader,
    AlertDialogTitle,
    AlertDialogTrigger,
} from "@/components/ui/alert-dialog";
import {
    Building2,
    Palette,
    Users,
    Shield,
    Bell,
    Contact,
    Link2,
    CreditCard,
    Settings2,
    ChevronRight,
    RefreshCw,
    Loader2,
} from "lucide-react";
import { cn } from "@/lib/utils";
import { toast } from "sonner";
import { usePermissionSet } from "@/hooks/useMyPermissions";

type SettingsCard = {
    title: string;
    description: string;
    icon: React.ComponentType<React.SVGProps<SVGSVGElement> & { className?: string }>;
    href: string;
    badge?: string;
    disabled?: boolean;
    /** The tenant permission the page behind the card checks; the card is shown only
     *  to holders. Was a `requiresAdmin` flag that nothing read, so every user saw
     *  every card and met a 403 behind several (walk 2026-12-03). */
    permission?: string;
    saasOnly?: boolean;
};

// The tenant-admin marker the settings, branding and group endpoints check.
const TENANT_ADMIN = "change_tenantgroup";

const settingsCards: SettingsCard[] = [
    {
        title: "Organization",
        description: "Company name, contact info, and general settings",
        icon: Building2,
        href: "/settings/organization",
        permission: TENANT_ADMIN,
    },
    {
        title: "Branding",
        description: "Logo, colors, and visual identity",
        icon: Palette,
        href: "/settings/branding",
        permission: TENANT_ADMIN,
    },
    {
        title: "Billing & Plans",
        description: "Subscription, invoices, and payment methods",
        icon: CreditCard,
        href: "/settings/billing",
        permission: TENANT_ADMIN,
        saasOnly: true,
    },
    {
        title: "Users & Groups",
        description: "Manage team members and permissions",
        icon: Users,
        href: "/editor/users",
        permission: "view_user",
    },
    {
        title: "Roles & Permissions",
        description: "Configure access control and roles",
        icon: Shield,
        href: "/editor/groups",
        permission: TENANT_ADMIN,
    },
    {
        title: "Notification Defaults",
        description: "Default channels new users start subscribed to per event",
        icon: Bell,
        href: "/settings/notifications",
        permission: TENANT_ADMIN,
    },
    {
        title: "Notifications",
        description: "Event-driven rules and recurring scheduled report digests",
        icon: Bell,
        href: "/settings/notification-rules",
        permission: "edit_notification_rules",
    },
    {
        title: "External Contacts",
        description: "People at your customers who receive customer-scoped notifications",
        icon: Contact,
        href: "/settings/notifications/external-contacts",
        permission: "view_externalcontact",
    },
    {
        title: "Integrations",
        description: "Connect external services and APIs",
        icon: Link2,
        href: "/settings/integrations",
        permission: "view_integrationconfig",
    },
];

function SettingsCardSkeleton() {
    return (
        <Card className="h-full">
            <CardHeader className="pb-3">
                <div className="flex items-start gap-3">
                    <Skeleton className="h-10 w-10 rounded-lg" />
                    <div className="flex-1 space-y-2">
                        <Skeleton className="h-5 w-32" />
                        <Skeleton className="h-4 w-48" />
                    </div>
                </div>
            </CardHeader>
        </Card>
    );
}

function DemoResetCard() {
    const [isResetting, setIsResetting] = useState(false);
    const [dialogOpen, setDialogOpen] = useState(false);
    const handleReset = async () => {
        setIsResetting(true);
        try {
            const data = await api.api_tenant_demo_reset_create({ scale: "small" });
            toast.success(data.message || "Data has been reset successfully.");
            setDialogOpen(false);
            // Reload the page to reflect new data
            window.location.reload();
        } catch (error) {
            toast.error(error instanceof Error ? error.message : "An error occurred");
        } finally {
            setIsResetting(false);
        }
    };

    return (
        <Card className="border-warning/40 bg-warning/5">
            <CardHeader className="pb-3">
                <div className="flex items-start gap-3">
                    <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg bg-warning/15">
                        <RefreshCw className="h-5 w-5 text-warning" />
                    </div>
                    <div className="flex-1 min-w-0">
                        <div className="flex items-center gap-2">
                            <CardTitle className="text-base">Reset Demo Data</CardTitle>
                            <Badge variant="warning" className="text-xs">
                                Demo Only
                            </Badge>
                        </div>
                        <CardDescription className="text-sm mt-1">
                            Reset all data to a fresh demo state for training
                        </CardDescription>
                    </div>
                    <AlertDialog open={dialogOpen} onOpenChange={setDialogOpen}>
                        <AlertDialogTrigger asChild>
                            <Button
                                variant="outline"
                                size="sm"
                                className="border-warning/50 hover:bg-warning/10"
                                disabled={isResetting}
                            >
                                {isResetting ? (
                                    <Loader2 className="h-4 w-4 animate-spin" />
                                ) : (
                                    "Reset"
                                )}
                            </Button>
                        </AlertDialogTrigger>
                        <AlertDialogContent>
                            <AlertDialogHeader>
                                <AlertDialogTitle>Reset Demo Data?</AlertDialogTitle>
                                <AlertDialogDescription>
                                    This will delete all current data and replace it with fresh demo data.
                                    This action cannot be undone.
                                </AlertDialogDescription>
                            </AlertDialogHeader>
                            <AlertDialogFooter>
                                <AlertDialogCancel disabled={isResetting}>Cancel</AlertDialogCancel>
                                <AlertDialogAction
                                    onClick={handleReset}
                                    disabled={isResetting}
                                    // Deletes every record: the destructive confirm, not amber.
                                    className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
                                >
                                    {isResetting ? (
                                        <>
                                            <Loader2 className="h-4 w-4 animate-spin mr-2" />
                                            Resetting...
                                        </>
                                    ) : (
                                        "Reset Data"
                                    )}
                                </AlertDialogAction>
                            </AlertDialogFooter>
                        </AlertDialogContent>
                    </AlertDialog>
                </div>
            </CardHeader>
        </Card>
    );
}

function SettingsCardItem({ card }: { card: SettingsCard }) {
    const Icon = card.icon;

    const content = (
        <Card className={cn(
            "h-full transition-all",
            card.disabled
                ? "opacity-60 cursor-not-allowed"
                : "hover:border-primary/50 hover:shadow-sm cursor-pointer"
        )}>
            <CardHeader className="pb-3">
                <div className="flex items-start gap-3">
                    <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg bg-primary/10">
                        <Icon className="h-5 w-5 text-primary" />
                    </div>
                    <div className="flex-1 min-w-0">
                        <div className="flex items-center gap-2">
                            <CardTitle className="text-base">{card.title}</CardTitle>
                            {card.badge && (
                                <Badge variant="secondary" className="text-xs">
                                    {card.badge}
                                </Badge>
                            )}
                        </div>
                        <CardDescription className="text-sm mt-1">
                            {card.description}
                        </CardDescription>
                    </div>
                    {!card.disabled && (
                        <ChevronRight className="h-5 w-5 text-muted-foreground shrink-0" />
                    )}
                </div>
            </CardHeader>
        </Card>
    );

    if (card.disabled) {
        return content;
    }

    return (
        <Link to={card.href} className="block">
            {content}
        </Link>
    );
}

export function SettingsPage() {
    const { tenant, isLoading, isDemo, isSaas } = useTenantContext();
    const { has } = usePermissionSet();

    // Filter cards on deployment mode, then on what the user may open.
    const visibleCards = settingsCards.filter((card) => {
        if (card.saasOnly && !isSaas) return false;
        if (card.permission && !has(card.permission)) return false;
        return true;
    });

    return (
        <div className="container mx-auto p-6 max-w-4xl">
            {/* Header */}
            <div className="mb-8">
                <div className="flex items-center gap-3">
                    <div className="flex h-12 w-12 items-center justify-center rounded-lg bg-primary/10">
                        <Settings2 className="h-6 w-6 text-primary" />
                    </div>
                    <div>
                        <h1 className="text-2xl font-bold">Settings</h1>
                        <p className="text-muted-foreground">
                            {isLoading ? (
                                <Skeleton className="h-4 w-48 mt-1" />
                            ) : (
                                <>Manage settings for {tenant?.name || "your organization"}</>
                            )}
                        </p>
                    </div>
                    {isDemo && (
                        <Badge variant="outline" className="ml-auto">
                            Demo Mode
                        </Badge>
                    )}
                </div>
            </div>

            {/* Tenant Info Card */}
            {!isLoading && tenant && (
                <Card className="mb-6 bg-muted/30">
                    <CardContent className="pt-6">
                        <div className="flex items-center gap-4">
                            {tenant.logo_url ? (
                                <img
                                    src={tenant.logo_url}
                                    alt={tenant.name}
                                    className="h-12 w-12 rounded-lg object-contain"
                                />
                            ) : (
                                <div className="flex h-12 w-12 items-center justify-center rounded-lg bg-primary text-primary-foreground font-bold text-lg">
                                    {tenant.name.charAt(0).toUpperCase()}
                                </div>
                            )}
                            <div className="flex-1">
                                <p className="font-medium">{tenant.name}</p>
                                <p className="text-sm text-muted-foreground">
                                    {tenant.slug}.yourapp.com
                                </p>
                            </div>
                            <div className="flex gap-2">
                                <Badge variant="outline">{tenant.tier}</Badge>
                                <Badge
                                    variant={tenant.status === "ACTIVE" ? "default" : "secondary"}
                                >
                                    {tenant.status}
                                </Badge>
                            </div>
                        </div>
                    </CardContent>
                </Card>
            )}

            {/* Settings Cards Grid */}
            <div className="grid gap-4 sm:grid-cols-2">
                {isLoading ? (
                    <>
                        <SettingsCardSkeleton />
                        <SettingsCardSkeleton />
                        <SettingsCardSkeleton />
                        <SettingsCardSkeleton />
                    </>
                ) : (
                    visibleCards.map((card) => (
                        <SettingsCardItem key={card.title} card={card} />
                    ))
                )}
            </div>

            {/* Demo Reset - only visible in demo mode */}
            {!isLoading && isDemo && (
                <div className="mt-8">
                    <h2 className="text-lg font-semibold mb-4">Demo Tools</h2>
                    <DemoResetCard />
                </div>
            )}
        </div>
    );
}
