import * as React from "react"
import { useMemo } from "react"
import { useQuery } from "@tanstack/react-query"
import {
    BookOpen,
    Bot,
    CalendarClock,
    CalendarDays,
    ChartGantt,
    CheckSquare,
    ClipboardList,
    FileWarning,
    ListOrdered,
    ClipboardCheck,
    Clock,
    Database,
    Factory,
    FileCheck,
    FileSignature,
    Files,
    Flame,
    Gauge,
    Grid3x3,
    GraduationCap,
    History,
    Home,
    LayoutDashboard,
    LineChart,
    MapPin,
    Package,
    PackageCheck,
    Send,
    PackageSearch,
    BadgeCheck,
    Recycle,
    Hammer,
    Boxes,
    Settings,
    ShieldCheck,
    Truck,
    Users,
    Wrench,
    Workflow,
    BarChart3,
    ListChecks,
    Undo2,
} from "lucide-react"

import { NavPages, NavPagesCollapsible, type Page } from "@/components/nav-pages"
import { NavUser } from "@/components/nav-user"
import { dueForCountOptions } from "@/hooks/useCycleCounts"
import { AppSidebarHeader } from "@/components/app-sidebar-header"
import {
    Sidebar,
    SidebarContent,
    SidebarFooter,
    SidebarHeader,
    SidebarRail,
} from "@/components/ui/sidebar"
import { ScrollArea } from "@/components/ui/scroll-area"
import { useAuthUser } from "@/hooks/useAuthUser"
import { LoginLink } from "@/components/login-link-sidebar"
import { useNeedsYou } from "@/hooks/useNeedsYou"
import { useMyPendingApprovals } from "@/hooks/useMyPendingApprovals"
import { usePermissionSet } from "@/hooks/useMyPermissions"
import { DATA_MANAGEMENT_VIEW_PERMS } from "@/lib/data-management/tables"

// Home - the landing page (available to all authenticated users, no header)
const homePages: Page[] = [
    { name: "Home", url: "/", icon: Home },
]

// Portal - Customer-facing (available to all users, no header)
const portalPages: Page[] = [
    { name: "Tracker", url: "/tracker", icon: MapPin },
]

// Production - MES / shop floor (staff only, collapsible)
const productionPages = [
    // Sentence case throughout the sidebar, as Scheduling already was (walk 2026-12-03).
    { name: "Work orders", url: "/production/work-orders", icon: Factory },
    { name: "WO control center", url: "/workorders", icon: LayoutDashboard },
    { name: "Processes", url: "/editor/processes", icon: Workflow },
]

// Scheduling - APS planning surfaces (staff only, collapsible). The Gantt is the
// board; calendar drives working windows; capacity is the coarse long-range layer
// above it; labor hours are its report. Names match the home tiles, and Requirements
// sits by the schedule it's read against (walk 2026-12-02).
const schedulingPages = [
    { name: "Schedule board", url: "/production/schedule", icon: ChartGantt },
    { name: "Requirements", url: "/production/requirements", icon: ClipboardList },
    { name: "Calendar", url: "/production/calendar", icon: CalendarDays },
    { name: "Capacity", url: "/production/capacity", icon: Grid3x3 },
    { name: "Staging", url: "/production/staging", icon: PackageCheck },
    { name: "Operator hours", url: "/production/labor-hours", icon: Clock },
]

// Supply - inbound material + suppliers (staff only, collapsible). "Materials"
// is the status-segmented hub that absorbs the old "Material Lots" + "Receiving
// Inspection" entries (lots are one lifecycle; the inspection queue is its
// "Awaiting inspection" lens).
const inventoryPages = [
    { name: "Incoming inspection", url: "/production/incoming", icon: PackageSearch },
    { name: "Outside processing", url: "/production/outside-processing", icon: Truck },
    { name: "Materials", url: "/production/material-lots", icon: Package },
    // Counting stock is an inventory operation, so it sits with Materials (2026-11-04);
    // the badge (what's due under each item's count class) is added below.
    { name: "Cycle counts", url: "/production/cycle-counts", icon: ListChecks },
    { name: "Receiving metrics", url: "/production/receiving-metrics", icon: BarChart3 },
    { name: "Shipping", url: "/production/shipments", icon: Send },
    { name: "Locations", url: "/production/locations", icon: MapPin },
    { name: "Receiving inspection plans", url: "/production/receiving-plans", icon: ClipboardCheck },
    { name: "Supplier quality", url: "/production/supplier-quality", icon: ShieldCheck },
    { name: "Approved suppliers", url: "/production/supplier-qualifications", icon: BadgeCheck },
    { name: "Part approvals", url: "/production/part-approvals", icon: FileCheck },
]

// Reman - Remanufacturing operations (staff only, collapsible)
const remanPages = [
    { name: "Dashboard", url: "/reman", icon: Recycle },
    { name: "Cores", url: "/reman/cores", icon: Package },
    { name: "Core lots", url: "/reman/core-lots", icon: Boxes },
    { name: "Ready to rebuild", url: "/reman/rebuild-queue", icon: Hammer },
    { name: "Components", url: "/reman/components", icon: Wrench },
]

// Quality - QMS (staff only, collapsible)
const qualityPages = [
    { name: "Dashboard", url: "/quality", icon: ShieldCheck },
    { name: "NCRs", url: "/quality/ncrs", icon: FileWarning },
    { name: "Customer returns", url: "/quality/returns", icon: Undo2 },
    { name: "CAPAs", url: "/quality/capas", icon: ClipboardList },
    { name: "Inspection records", url: "/editor/quality-reports", icon: ClipboardCheck },
    { name: "Change control", url: "/quality/change-control", icon: FileSignature },
    { name: "Quarantined parts", url: "/production/dispositions", icon: PackageSearch },
    { name: "Training", url: "/quality/training", icon: GraduationCap },
    { name: "Calibrations", url: "/quality/calibrations", icon: Gauge },
    { name: "Heat map", url: "/heatmap", icon: Flame },
]

// Tools - standalone links (no section header)
const toolsPages = [
    { name: "Documents", url: "/documents", icon: Files },
    { name: "Analytics", url: "/analysis", icon: LineChart },
    { name: "AI chat", url: "/ai-chat", icon: Bot },
]

// Admin - Configuration/CRUD (collapsible). Items are individually
// permission-gated in the component. The sidebar holds what runs the business day
// to day or week to week; shared config touched monthly or yearly (work centers,
// step timings, repair codes…) lives in Data Management only.

// Help - available to all authenticated users (at top of nav)
const helpPages: Page[] = [
    { name: "Help & Docs", url: "/docs/", icon: BookOpen, external: true },
]

export function AppSidebar({
    ...props
}: React.ComponentProps<typeof Sidebar>) {
    const { data: user } = useAuthUser()
    // The Inbox badge is the "Needs you" total: one count everywhere (same query as the
    // home card).
    const { data: needsYou } = useNeedsYou(8)
    const { data: myApprovals } = useMyPendingApprovals()
    const { hasAny, isLoading: permissionsLoading } = usePermissionSet()

    const isAuthenticated = !!user

    // Permission-based visibility
    // Platform staff (your SaaS employees) bypass permission checks for support access
    const isPlatformStaff = user?.is_staff ?? false

    // A customer (portal user) never gets the staff sections: view_orders would
    // otherwise open Production and Scheduling, whose pages refuse them. Approvals
    // sent to them still show, on their own permissions.
    const isStaffUser = user?.user_type !== "PORTAL"

    // Show sections based on effective permissions
    const showPersonal = isPlatformStaff || hasAny('respond_to_approval', 'view_approvalrequest')
    const showProduction = isPlatformStaff || (isStaffUser && hasAny('view_workorder', 'view_orders', 'view_processes'))
    const showInventory = isPlatformStaff || (isStaffUser && hasAny('view_materiallot', 'view_receivinginspectionplan'))
    const showReman = isPlatformStaff || (isStaffUser && hasAny('view_core', 'view_harvestedcomponent'))
    const showQuality = isPlatformStaff || (isStaffUser && hasAny('view_qualityreports', 'view_capa', 'view_trainingrecord'))
    const showApprovals = isPlatformStaff || hasAny('view_approvalrequest', 'respond_to_approval')
    const showTools = isPlatformStaff || hasAny('view_documents', 'view_chatsession')

    // Admin items gate individually: user/tenant admin needs the management
    // perms, but Work Centers is floor master data (a Production Manager holds
    // change_workcenter without add_user), and audit viewing is staff-wide.
    // Orders (the staff order book) leads Production, for those who may see orders.
    const productionPagesForUser = useMemo(() => [
        ...(isPlatformStaff || hasAny('view_orders')
            ? [{ name: "Orders", url: "/production/orders", icon: ListOrdered }] : []),
        ...productionPages,
    ], [isPlatformStaff, hasAny])

    const isUserAdmin = isPlatformStaff || hasAny('change_tenantgroup', 'add_user', 'change_user')
    const adminPages = useMemo(() => [
        ...(isUserAdmin ? [
            { name: "Settings", url: "/settings", icon: Settings },
            { name: "User management", url: "/admin/users", icon: Users },
        ] : []),
        // Data Management lists each table the user can view, so it shows to anyone who
        // can view one — a Production Manager maintaining work centers or step timings
        // needs it without holding user-admin perms.
        ...(isPlatformStaff || hasAny(...DATA_MANAGEMENT_VIEW_PERMS)
            ? [{ name: "Data management", url: "/admin/data-management", icon: Database }] : []),
        ...(isPlatformStaff || hasAny('view_auditlog')
            ? [{ name: "Audit log", url: "/admin/audit-log", icon: History }] : []),
        // eslint-disable-next-line react-hooks/exhaustive-deps -- hasAny is stable per permission load
    ], [isUserAdmin, isPlatformStaff, permissionsLoading])
    const showAdmin = adminPages.length > 0

    const inboxCount = needsYou?.total ?? 0

    // Build personal pages with dynamic badge
    const personalPagesWithBadge: Page[] = useMemo(() => [
        { name: "Inbox", url: "/inbox", icon: CheckSquare, badge: inboxCount || undefined,
          badgeTitle: inboxCount ? `${inboxCount} to do` : undefined },
    ], [inboxCount])

    // Supply, with what's due for counting on Cycle Counts.
    const { data: dueForCount } = useQuery({
        ...dueForCountOptions(),
        enabled: isAuthenticated && !permissionsLoading && hasAny('view_cyclecount'),
    })
    const inventoryPagesWithBadge: Page[] = useMemo(() => inventoryPages.map((p) =>
        p.url === "/production/cycle-counts" ? { ...p, badge: dueForCount?.length || undefined } : p,
    ), [dueForCount])

    // Build approvals pages with dynamic badge
    const approvalCount = myApprovals?.length ?? 0
    const approvalsPagesWithBadge: Page[] = useMemo(() => [
        { name: "Overview", url: "/approvals", icon: FileSignature, badge: approvalCount || undefined },
        { name: "History", url: "/approvals/history", icon: History },
    ], [approvalCount])

    // Don't render permission-gated sections while loading permissions
    const showPermissionGatedSections = isAuthenticated && !permissionsLoading

    return (
        <Sidebar collapsible="icon" {...props}>
            <SidebarHeader>
                <AppSidebarHeader />
            </SidebarHeader>
            <SidebarContent>
                <ScrollArea className="h-full">
                    {/* Home - landing page, available to all authenticated users */}
                    {isAuthenticated && <NavPages pages={homePages} />}

                    {/* Help & Docs - available to all authenticated users */}
                    {isAuthenticated && <NavPages pages={helpPages} />}

                    {/* Portal - available to all authenticated users */}
                    {isAuthenticated && <NavPages pages={portalPages} />}

                    {showPermissionGatedSections && (
                        <>
                            {/* Personal - users who can respond to approvals */}
                            {showPersonal && (
                                <NavPages title="Personal" pages={personalPagesWithBadge} />
                            )}

                            {/* Production - users with production view permissions */}
                            {showProduction && (
                                <NavPagesCollapsible
                                    title="Production"
                                    icon={Factory}
                                    pages={productionPagesForUser}
                                    defaultOpen={true}
                                />
                            )}

                            {/* Scheduling - APS board + reports */}
                            {showProduction && (
                                <NavPagesCollapsible
                                    title="Scheduling"
                                    icon={CalendarClock}
                                    pages={schedulingPages}
                                    defaultOpen={false}
                                />
                            )}

                            {/* Supply - inbound material + suppliers */}
                            {showInventory && (
                                <NavPagesCollapsible
                                    title="Supply"
                                    icon={Truck}
                                    pages={inventoryPagesWithBadge}
                                    defaultOpen={false}
                                />
                            )}

                            {/* Reman - users with reman view permissions */}
                            {showReman && (
                                <NavPagesCollapsible
                                    title="Remanufacturing"
                                    icon={Recycle}
                                    pages={remanPages}
                                    defaultOpen={false}
                                />
                            )}

                            {/* Quality - users with quality view permissions */}
                            {showQuality && (
                                <NavPagesCollapsible
                                    title="Quality"
                                    icon={ShieldCheck}
                                    pages={qualityPages}
                                    defaultOpen={true}
                                />
                            )}

                            {/* Approvals - users who can view/respond to approvals */}
                            {showApprovals && (
                                <NavPagesCollapsible
                                    title="Approvals"
                                    icon={FileSignature}
                                    pages={approvalsPagesWithBadge}
                                    defaultOpen={false}
                                    openWhenWaiting
                                />
                            )}

                            {/* Tools - users with document/chat access */}
                            {/* Its own section: ungrouped under Approvals, these read as
                                Approvals' children (visual sweep 2026-12-02). */}
                            {showTools && (
                                <NavPagesCollapsible
                                    title="Tools"
                                    icon={Wrench}
                                    pages={toolsPages}
                                    defaultOpen={true}
                                />
                            )}

                            {/* Admin - tenant admins only */}
                            {showAdmin && (
                                <NavPagesCollapsible
                                    title="Admin"
                                    icon={Settings}
                                    pages={adminPages}
                                    defaultOpen={false}
                                />
                            )}
                        </>
                    )}
                </ScrollArea>
            </SidebarContent>
            <SidebarFooter>
                {user ? <NavUser user={user} /> : <LoginLink />}
            </SidebarFooter>
            <SidebarRail />
        </Sidebar>
    )
}