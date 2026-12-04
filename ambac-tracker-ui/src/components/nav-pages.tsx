import { useEffect, useState } from "react"
import { Link, useRouterState } from "@tanstack/react-router"
import { ChevronDown, type LucideIcon } from "lucide-react"

import {
    SidebarGroup,
    SidebarGroupLabel,
    SidebarMenu,
    SidebarMenuButton,
    SidebarMenuItem,
    SidebarMenuBadge,
    useSidebar,
} from "@/components/ui/sidebar"
import {
    Collapsible,
    CollapsibleContent,
    CollapsibleTrigger,
} from "@/components/ui/collapsible"
import {
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuLabel,
    DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { cn } from "@/lib/utils"
import { ALL_TABLES } from "@/lib/data-management/tables"

export type Page = {
    name: string
    url: string
    icon: LucideIcon
    badge?: number | string
    /** What the badge counts, on hover ("32 to do") — beside the bell's unread
     *  count, two bare numbers read as one count disagreeing with itself. */
    badgeTitle?: string
    external?: boolean  // Opens in new tab as regular link
}

const hasBadge = (p: Page) => p.badge !== undefined && p.badge !== 0

const DM_URL = "/admin/data-management"
/** Pages without a sidebar entry, and the entry they belong under: [path prefix, entry url]. */
const NAV_ALIASES: [string, string][] = [
    ["/production/receiving-inspection", "/production/incoming"],
    ["/spc", "/analysis"],
]
/** Every Data management table's list and create pages (path only). */
const DM_PATHS = ALL_TABLES
    .flatMap((t) => [t.list, t.add, ...(t.children ?? []).flatMap((c) => [c.list, c.add])])
    .filter((u): u is string => !!u)
    .map((u) => u.split("?")[0])

/** The url of the group's page the current location is in: the longest url that is the
 *  path or a parent of it, so /quality/training/matrix marks "Training matrix", not
 *  "Training" as well. No item was ever marked active (walk 2026-12-03). */
function useActiveUrl(pages: Page[]): string | undefined {
    const pathname = useRouterState({ select: (s) => s.location.pathname })
    let best: string | undefined
    for (const p of pages) {
        if (p.external) continue
        const hit = p.url === "/" ? pathname === "/" : pathname === p.url || pathname.startsWith(`${p.url}/`)
        if (hit && (!best || p.url.length > best.length)) best = p.url
    }
    // A page with no entry of its own lights the entry it's reached from.
    if (!best) {
        const under = (u: string) => pathname === u || pathname.startsWith(`${u}/`)
        const alias = NAV_ALIASES.find(([prefix]) => under(prefix))?.[1]
        if (alias && pages.some((p) => p.url === alias)) best = alias
        // A table page reached from Data management (step timings, shifts…): light
        // Data management, as its breadcrumb does.
        else if (pages.some((p) => p.url === DM_URL) && DM_PATHS.some(under)) best = DM_URL
    }
    return best
}

/** One nav item. In the icon-only sidebar the badge (hidden there) becomes a dot on
 *  the icon, and the item's name is its tooltip (visual sweep 2026-12-02). */
function NavItem({ item, active = false }: { item: Page; active?: boolean }) {
    const inner = (
        <>
            <span className="relative">
                <item.icon className="size-4" />
                {hasBadge(item) && (
                    <span aria-hidden
                          className="absolute -right-1 -top-1 hidden size-2 rounded-full bg-primary group-data-[collapsible=icon]:block" />
                )}
            </span>
            <span>{item.name}</span>
        </>
    )
    return (
        <SidebarMenuItem>
            <SidebarMenuButton asChild isActive={active}
                tooltip={hasBadge(item) ? `${item.name} · ${item.badgeTitle ?? item.badge}` : item.name}>
                {item.external ? (
                    <a href={item.url} target="_blank" rel="noopener noreferrer">{inner}</a>
                ) : (
                    <Link to={item.url}>{inner}</Link>
                )}
            </SidebarMenuButton>
            {hasBadge(item) && (
                <SidebarMenuBadge title={item.badgeTitle}>{item.badge}</SidebarMenuBadge>
            )}
        </SidebarMenuItem>
    )
}

// Simple flat list of nav items (no header)
export function NavPages({
    title,
    pages,
}: {
    title?: string
    pages: Page[]
}) {
    const activeUrl = useActiveUrl(pages)
    return (
        <SidebarGroup>
            {title && <SidebarGroupLabel>{title}</SidebarGroupLabel>}
            <SidebarMenu>
                {pages.map((item) => <NavItem key={item.name} item={item} active={item.url === activeUrl} />)}
            </SidebarMenu>
        </SidebarGroup>
    )
}

/** A section in the icon-only rail: ONE icon, its links in a flyout beside it. Every
 *  link as an icon made a 50-icon rail; a closed section rendered nothing and left a gap
 *  (visual sweep 2026-12-02). A dot when anything inside has a count. */
function RailSection({ title, icon: Icon, pages }: { title: string; icon: LucideIcon; pages: Page[] }) {
    const total = pages.reduce((n, p) => n + (typeof p.badge === "number" ? p.badge : 0), 0)
    return (
        <SidebarGroup>
            <SidebarMenu>
                <SidebarMenuItem>
                    <DropdownMenu>
                        <DropdownMenuTrigger asChild>
                            <SidebarMenuButton tooltip={total ? `${title} · ${total}` : title} aria-label={title}>
                                <span className="relative">
                                    <Icon className="size-4" />
                                    {total > 0 && (
                                        <span aria-hidden className="absolute -right-1 -top-1 size-2 rounded-full bg-primary" />
                                    )}
                                </span>
                                <span>{title}</span>
                            </SidebarMenuButton>
                        </DropdownMenuTrigger>
                        <DropdownMenuContent side="right" align="start" className="w-56">
                            <DropdownMenuLabel>{title}</DropdownMenuLabel>
                            {pages.map((p) => (
                                <DropdownMenuItem key={p.name} asChild>
                                    <Link to={p.url} className="flex items-center gap-2">
                                        <p.icon className="size-4" />
                                        <span className="flex-1">{p.name}</span>
                                        {hasBadge(p) && (
                                            <span className="text-xs tabular-nums text-muted-foreground" title={p.badgeTitle}>{p.badge}</span>
                                        )}
                                    </Link>
                                </DropdownMenuItem>
                            ))}
                        </DropdownMenuContent>
                    </DropdownMenu>
                </SidebarMenuItem>
            </SidebarMenu>
        </SidebarGroup>
    )
}

// Collapsible section with header
export function NavPagesCollapsible({
    title,
    pages,
    icon,
    defaultOpen = true,
    openWhenWaiting = false,
}: {
    title: string
    pages: Page[]
    /** The section's icon in the icon-only rail. */
    icon?: LucideIcon
    defaultOpen?: boolean
    /** Open the section when any of its pages has a count (Approvals: something waits
     *  on the user, so don't hide it behind a closed header). */
    openWhenWaiting?: boolean
}) {
    const [isOpen, setIsOpen] = useState(defaultOpen)
    const activeUrl = useActiveUrl(pages)
    const waiting = pages.some((p) => typeof p.badge === "number" && p.badge > 0)
    // A closed section mustn't hide the page you're on, nor (opted in) work waiting.
    // On the change only, so the user can still close it afterwards.
    useEffect(() => { if (activeUrl) setIsOpen(true) }, [activeUrl])
    useEffect(() => { if (openWhenWaiting && waiting) setIsOpen(true) }, [openWhenWaiting, waiting])
    const iconOnly = useSidebar().state === "collapsed"
    if (iconOnly) {
        return <RailSection title={title} icon={icon ?? pages[0]?.icon ?? ChevronDown} pages={pages} />
    }

    // Sum numeric badges from child pages so a collapsed section can still
    // signal "there's work in here" without the user having to expand it.
    // Without this a QA inspector with 5 pending approvals sees only the
    // section header + chevron — no numeric cue that anything is waiting.
    // When the section is expanded, per-page badges take over and this
    // aggregate hides (avoids double-counting the same items).
    const totalBadge = pages.reduce(
        (acc, p) => acc + (typeof p.badge === "number" ? p.badge : 0),
        0,
    )

    return (
        <SidebarGroup>
            <Collapsible open={isOpen} onOpenChange={setIsOpen}>
                {/* A real button: the trigger rendered as a <div aria-expanded>, which the
                    keyboard couldn't reach (walk 2026-12-03). */}
                <CollapsibleTrigger asChild>
                    <SidebarGroupLabel asChild className="w-full cursor-pointer hover:bg-sidebar-accent rounded-md transition-colors flex items-center justify-between pr-2">
                        <button type="button">
                        <span className="flex items-center gap-2">
                            <span>{title}</span>
                            {!isOpen && totalBadge > 0 && (
                                <SidebarMenuBadge className="static ml-0">
                                    {totalBadge}
                                </SidebarMenuBadge>
                            )}
                        </span>
                        <ChevronDown
                            className={cn(
                                "h-4 w-4 transition-transform duration-200",
                                isOpen && "rotate-180"
                            )}
                        />
                        </button>
                    </SidebarGroupLabel>
                </CollapsibleTrigger>
                <CollapsibleContent>
                    <SidebarMenu>
                        {pages.map((item) => <NavItem key={item.name} item={item} active={item.url === activeUrl} />)}
                    </SidebarMenu>
                </CollapsibleContent>
            </Collapsible>
        </SidebarGroup>
    )
}
