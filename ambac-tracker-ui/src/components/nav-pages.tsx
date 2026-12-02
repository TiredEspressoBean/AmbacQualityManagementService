import { useState } from "react"
import { Link } from "@tanstack/react-router"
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
import { cn } from "@/lib/utils"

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

/** One nav item. In the icon-only sidebar the badge (hidden there) becomes a dot on
 *  the icon, and the item's name is its tooltip (visual sweep 2026-12-02). */
function NavItem({ item }: { item: Page }) {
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
            <SidebarMenuButton asChild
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
    return (
        <SidebarGroup>
            {title && <SidebarGroupLabel>{title}</SidebarGroupLabel>}
            <SidebarMenu>
                {pages.map((item) => <NavItem key={item.name} item={item} />)}
            </SidebarMenu>
        </SidebarGroup>
    )
}

// Collapsible section with header
export function NavPagesCollapsible({
    title,
    pages,
    defaultOpen = true,
}: {
    title: string
    pages: Page[]
    defaultOpen?: boolean
}) {
    const [isOpen, setIsOpen] = useState(defaultOpen)
    // Icon-only sidebar: there is no header to open a section with, so every
    // section's items show as icons. A closed section rendered nothing and left a
    // blank gap (visual sweep 2026-12-02).
    const iconOnly = useSidebar().state === "collapsed"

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
            <Collapsible open={isOpen || iconOnly} onOpenChange={setIsOpen}>
                <CollapsibleTrigger asChild>
                    <SidebarGroupLabel className="cursor-pointer hover:bg-sidebar-accent rounded-md transition-colors flex items-center justify-between pr-2">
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
                    </SidebarGroupLabel>
                </CollapsibleTrigger>
                <CollapsibleContent>
                    <SidebarMenu>
                        {pages.map((item) => <NavItem key={item.name} item={item} />)}
                    </SidebarMenu>
                </CollapsibleContent>
            </Collapsible>
        </SidebarGroup>
    )
}
