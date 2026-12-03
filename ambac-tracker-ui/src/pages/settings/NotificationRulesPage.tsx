/**
 * Notifications admin page — combined rule + schedule management.
 *
 * Top-level tabs: Rules | Schedules.
 * Each section has its own scope sub-tabs (Tenant / Customer / Personal for
 * rules; Tenant / Customer for schedules — personal schedules are managed
 * from /profile/notifications, not here).
 *
 * Routed at /settings/notification-rules (URL stays the same for now to
 * avoid breaking bookmarks). Rule edit pages route off
 * `/settings/notification-rules/$scope/$ruleId/edit`; schedule edit pages
 * route off `/settings/notification-schedules/$scope/$scheduleId/edit`.
 */
import { useMemo, useState } from "react";
import { Link, useNavigate } from "@tanstack/react-router";
import { ArrowLeft, Bell, Building2, CalendarClock, Contact, Pencil, Plus, Trash2, User as UserIcon } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Switch } from "@/components/ui/switch";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";

import { useRetrieveCompanies } from "@/hooks/useRetrieveCompanies";
import { useTenantGroups } from "@/hooks/useTenantGroups";
import { usePermissionSet } from "@/hooks/useMyPermissions";
import {
    useCustomerRules,
    useDeleteCustomerRule,
    useDeletePersonalRule,
    useDeleteTenantRule,
    usePersonalRules,
    useTenantRules,
    useUpdateCustomerRule,
    useUpdatePersonalRule,
    useUpdateTenantRule,
    type CustomerRule,
    type PersonalRule,
    type TenantRule,
} from "@/hooks/notificationRules";
import {
    useCustomerSchedules,
    useDeleteCustomerSchedule,
    useDeleteTenantSchedule,
    useScheduledContentProviders,
    useTenantSchedules,
    useUpdateCustomerSchedule,
    useUpdateTenantSchedule,
    type CustomerSchedule,
    type TenantSchedule,
} from "@/hooks/notificationSchedules";
import { useNotificationEventCatalog } from "@/lib/notifications/eventCatalog";
import { getPayloadFields } from "@/lib/notifications/payloadSchemas";
import { parseCelToRoot, rootToEnglish } from "@/lib/notifications/simpleConditions";

type Scope = "tenant" | "customer" | "personal";

const SCOPE_LABELS: Record<Scope, string> = {
    tenant: "Staff",
    customer: "Customers",
    personal: "Personal",
};

const SCOPE_DESCRIPTIONS: Record<Scope, string> = {
    tenant: "Sent for any matching event in the organization. Set up by an admin.",
    customer:
        "Sent only for events about one customer, including to that customer's outside contacts.",
    personal:
        "Each person sets up their own. Sent to you.",
};

type Section = "rules" | "schedules";
type AdminScope = "tenant" | "customer";

export function NotificationRulesPage() {
    const navigate = useNavigate();
    const [section, setSection] = useState<Section>("rules");
    const [ruleScopeTab, setRuleScopeTab] = useState<Scope>("tenant");
    const [scheduleScopeTab, setScheduleScopeTab] = useState<AdminScope>("tenant");

    const handleNewRule = () =>
        navigate({
            to: "/settings/notification-rules/$scope/new",
            params: { scope: ruleScopeTab },
        });

    const handleEditRule = (id: string, scope: Scope) =>
        navigate({
            to: "/settings/notification-rules/$scope/$ruleId/edit",
            params: { scope, ruleId: id },
        });

    const handleNewSchedule = () =>
        navigate({
            to: "/settings/notification-schedules/$scope/new",
            params: { scope: scheduleScopeTab },
        });

    const handleEditSchedule = (id: string, scope: AdminScope) =>
        navigate({
            to: "/settings/notification-schedules/$scope/$scheduleId/edit",
            params: { scope, scheduleId: id },
        });

    // Tenant and customer rules and schedules are tenant configuration; a personal rule
    // is anyone's own. The button was offered to people the API then refused.
    const { has } = usePermissionSet();
    const mayAddRule = ruleScopeTab === "personal" || has("edit_notification_rules");
    const mayAddSchedule = has("edit_notification_schedules");

    const newButton =
        section === "rules" ? (
            mayAddRule && <Button onClick={handleNewRule} className="shrink-0">
                <Plus className="h-4 w-4 mr-2" />
                New rule
            </Button>
        ) : (
            mayAddSchedule && <Button onClick={handleNewSchedule} className="shrink-0">
                <Plus className="h-4 w-4 mr-2" />
                New schedule
            </Button>
        );

    return (
        <div className="container mx-auto p-6 max-w-6xl">
            <div className="mb-6">
                <Link
                    to="/settings"
                    className="inline-flex items-center text-sm text-muted-foreground hover:text-foreground mb-4"
                >
                    <ArrowLeft className="h-4 w-4 mr-1" />
                    Back to Settings
                </Link>
                <div className="flex items-start justify-between gap-4">
                    <div className="flex items-center gap-3">
                        <div className="flex h-10 w-10 items-center justify-center rounded-lg bg-primary/10">
                            <Bell className="h-5 w-5 text-primary" />
                        </div>
                        <div>
                            <h1 className="text-2xl font-bold">Notifications</h1>
                            <p className="text-muted-foreground text-sm">
                                Event-driven rules and recurring scheduled digests.
                            </p>
                        </div>
                    </div>
                    <div className="flex shrink-0 items-center gap-2">
                        {/* Customer-side recipients the customer-scoped rules and schedules pick from. */}
                        <Button variant="outline" asChild>
                            <Link to="/settings/notifications/external-contacts">
                                <Contact className="h-4 w-4 mr-2" />
                                External contacts
                            </Link>
                        </Button>
                        {newButton}
                    </div>
                </div>
            </div>

            <Tabs value={section} onValueChange={(v) => setSection(v as Section)}>
                <TabsList>
                    <TabsTrigger value="rules">
                        <Bell className="h-4 w-4 mr-2" />
                        Rules
                    </TabsTrigger>
                    <TabsTrigger value="schedules">
                        <CalendarClock className="h-4 w-4 mr-2" />
                        Schedules
                    </TabsTrigger>
                </TabsList>

                <TabsContent value="rules" className="mt-4">
                    <Tabs value={ruleScopeTab} onValueChange={(v) => setRuleScopeTab(v as Scope)}>
                        <TabsList>
                            <TabsTrigger value="tenant">
                                <Building2 className="h-4 w-4 mr-2" />
                                Staff
                            </TabsTrigger>
                            <TabsTrigger value="customer">
                                <Building2 className="h-4 w-4 mr-2" />
                                Customers
                            </TabsTrigger>
                            <TabsTrigger value="personal">
                                <UserIcon className="h-4 w-4 mr-2" />
                                Personal
                            </TabsTrigger>
                        </TabsList>
                        <TabsContent value="tenant" className="mt-4">
                            <TenantRulesCard onEdit={(id) => handleEditRule(id, "tenant")} />
                        </TabsContent>
                        <TabsContent value="customer" className="mt-4">
                            <CustomerRulesCard onEdit={(id) => handleEditRule(id, "customer")} />
                        </TabsContent>
                        <TabsContent value="personal" className="mt-4">
                            <PersonalRulesCard onEdit={(id) => handleEditRule(id, "personal")} />
                        </TabsContent>
                    </Tabs>
                </TabsContent>

                <TabsContent value="schedules" className="mt-4">
                    <Tabs
                        value={scheduleScopeTab}
                        onValueChange={(v) => setScheduleScopeTab(v as AdminScope)}
                    >
                        <TabsList>
                            <TabsTrigger value="tenant">
                                <Building2 className="h-4 w-4 mr-2" />
                                Staff
                            </TabsTrigger>
                            <TabsTrigger value="customer">
                                <Building2 className="h-4 w-4 mr-2" />
                                Customers
                            </TabsTrigger>
                        </TabsList>
                        <TabsContent value="tenant" className="mt-4">
                            <TenantSchedulesCard
                                onEdit={(id) => handleEditSchedule(id, "tenant")}
                            />
                        </TabsContent>
                        <TabsContent value="customer" className="mt-4">
                            <CustomerSchedulesCard
                                onEdit={(id) => handleEditSchedule(id, "customer")}
                            />
                        </TabsContent>
                    </Tabs>
                </TabsContent>
            </Tabs>
        </div>
    );
}

// =============================================================================
// Scope cards — one query each, only fires when its tab is mounted.
// =============================================================================

function TenantRulesCard({ onEdit }: { onEdit: (id: string) => void }) {
    const { data, isLoading } = useTenantRules();
    const { data: groupsResp } = useTenantGroups();
    const updateRule = useUpdateTenantRule();
    const deleteRule = useDeleteTenantRule();

    const groupNameById = useMemo(() => {
        const map = new Map<string, string>();
        for (const g of groupsResp?.results ?? []) map.set(String(g.id), g.name);
        return map;
    }, [groupsResp]);

    return (
        <ScopeCard scope="tenant">
            {renderTable({
                isLoading,
                rules: data?.results ?? [],
                renderRow: (r: TenantRule) => (
                    <TenantRuleRow
                        key={r.id}
                        rule={r}
                        groupNameById={groupNameById}
                        onEdit={() => onEdit(r.id)}
                        onToggle={(enabled) =>
                            updateRule.mutate({ id: r.id, data: { enabled } })
                        }
                        onDelete={() => deleteRule.mutate(r.id)}
                    />
                ),
            })}
        </ScopeCard>
    );
}

function CustomerRulesCard({ onEdit }: { onEdit: (id: string) => void }) {
    const { data, isLoading } = useCustomerRules();
    const { data: groupsResp } = useTenantGroups();
    const { data: companiesResp } = useRetrieveCompanies();
    const updateRule = useUpdateCustomerRule();
    const deleteRule = useDeleteCustomerRule();

    const groupNameById = useMemo(() => {
        const map = new Map<string, string>();
        for (const g of groupsResp?.results ?? []) map.set(String(g.id), g.name);
        return map;
    }, [groupsResp]);

    const companyNameById = useMemo(() => {
        const map = new Map<string, string>();
        for (const c of companiesResp?.results ?? []) map.set(String(c.id), c.name);
        return map;
    }, [companiesResp]);

    return (
        <ScopeCard scope="customer">
            {renderTable({
                isLoading,
                rules: data?.results ?? [],
                renderRow: (r: CustomerRule) => (
                    <CustomerRuleRow
                        key={r.id}
                        rule={r}
                        groupNameById={groupNameById}
                        companyNameById={companyNameById}
                        onEdit={() => onEdit(r.id)}
                        onToggle={(enabled) =>
                            updateRule.mutate({ id: r.id, data: { enabled } })
                        }
                        onDelete={() => deleteRule.mutate(r.id)}
                    />
                ),
            })}
        </ScopeCard>
    );
}

function PersonalRulesCard({ onEdit }: { onEdit: (id: string) => void }) {
    const { data, isLoading } = usePersonalRules();
    const updateRule = useUpdatePersonalRule();
    const deleteRule = useDeletePersonalRule();

    return (
        <ScopeCard scope="personal">
            {renderTable({
                isLoading,
                rules: data?.results ?? [],
                renderRow: (r: PersonalRule) => (
                    <PersonalRuleRow
                        key={r.id}
                        rule={r}
                        onEdit={() => onEdit(r.id)}
                        onToggle={(enabled) =>
                            updateRule.mutate({ id: r.id, data: { enabled } })
                        }
                        onDelete={() => deleteRule.mutate(r.id)}
                    />
                ),
            })}
        </ScopeCard>
    );
}

// =============================================================================
// Shared UI bits
// =============================================================================

function ScopeCard({ scope, children }: { scope: Scope; children: React.ReactNode }) {
    return (
        <Card>
            <CardHeader>
                <CardTitle className="text-lg">{SCOPE_LABELS[scope]}</CardTitle>
                <CardDescription>{SCOPE_DESCRIPTIONS[scope]}</CardDescription>
            </CardHeader>
            <CardContent>{children}</CardContent>
        </Card>
    );
}

function renderTable<T extends { id: string }>({
    isLoading,
    rules,
    renderRow,
}: {
    isLoading: boolean;
    rules: T[];
    renderRow: (rule: T) => React.ReactNode;
}) {
    if (isLoading) {
        return <p className="text-sm text-muted-foreground py-8 text-center">Loading…</p>;
    }
    if (rules.length === 0) {
        return (
            <p className="text-sm text-muted-foreground py-8 text-center">
                No rules here yet.
            </p>
        );
    }
    return (
        <Table>
            <TableHeader>
                <TableRow>
                    <TableHead>Name</TableHead>
                    <TableHead>Event</TableHead>
                    <TableHead>When</TableHead>
                    <TableHead>Recipients</TableHead>
                    <TableHead>Channels</TableHead>
                    <TableHead>Active</TableHead>
                    <TableHead />
                </TableRow>
            </TableHeader>
            <TableBody>{rules.map(renderRow)}</TableBody>
        </Table>
    );
}

function EventCell({ eventCode }: { eventCode: string | undefined }) {
    const { events } = useNotificationEventCatalog();
    const event = events.find((e) => e.code === eventCode);
    return <Badge variant="outline">{event?.label ?? eventCode ?? "—"}</Badge>;
}

function ConditionsCell({ source, eventCode }: { source: string | undefined; eventCode?: string }) {
    if (!source) return <span className="text-xs text-muted-foreground">always</span>;
    // A condition the simple builder can read is said in words ("Gate equals equipment
    // down and Cause equals calibration"), the expression on hover; only an Advanced
    // one shows as code (T2, walk 2026-12-02).
    const fields = eventCode ? getPayloadFields(eventCode) : [];
    const root = fields.length ? parseCelToRoot(source, fields) : null;
    if (root && root.children.length) {
        return (
            <span className="block max-w-[16rem] whitespace-normal text-xs" title={source}>
                {rootToEnglish(root, fields).map((p, i) => (
                    <span key={i} className={p.emphasis ? "font-medium" : undefined}>{p.text}</span>
                ))}
            </span>
        );
    }
    // Wraps within the column and clamps, so a long expression can't run into Recipients.
    return (
        <code className="line-clamp-3 block max-w-[16rem] whitespace-normal break-all rounded bg-muted px-1.5 py-0.5 font-mono text-xs"
            title={source}>
            {source}
        </code>
    );
}

function ChannelsCell({ channels }: { channels: readonly string[] }) {
    return (
        <div className="flex gap-1">
            {channels.includes("in_app") && <Badge variant="secondary">In-app</Badge>}
            {channels.includes("email") && <Badge variant="secondary">Email</Badge>}
        </div>
    );
}

function RowActions({
    enabled,
    name,
    onToggle,
    onEdit,
    onDelete,
    personal = false,
}: {
    enabled: boolean;
    /** The rule's name, so each control says which rule it acts on. */
    name: string;
    onToggle: (enabled: boolean) => void;
    onEdit: () => void;
    onDelete: () => void;
    /** The viewer's own rule: always theirs to change. */
    personal?: boolean;
}) {
    // Staff and customer rules are tenant configuration: the server gates their change
    // and delete on these perms, so someone without them saw live switches and buttons
    // that were then refused (walk 2026-12-03). They see the state, read-only.
    const { has } = usePermissionSet();
    const mayChange = personal || has("change_notificationrule");
    const mayDelete = personal || has("delete_notificationrule");
    return (
        <>
            <TableCell>
                <Switch checked={enabled} onCheckedChange={onToggle} disabled={!mayChange}
                    aria-label={`Active: ${name}`} />
            </TableCell>
            {/* Side by side: once table cells wrapped, the two icons stacked (89px rows). */}
            <TableCell className="whitespace-nowrap text-right">
                {mayChange && (
                    <Button size="icon" variant="ghost" aria-label={`Edit ${name}`} onClick={onEdit}>
                        <Pencil className="h-4 w-4" />
                    </Button>
                )}
                {mayDelete && (
                    <Button size="icon" variant="ghost" aria-label={`Delete ${name}`} onClick={onDelete}>
                        <Trash2 className="h-4 w-4" />
                    </Button>
                )}
            </TableCell>
        </>
    );
}

// Backend `channels` is typed as `unknown` in the zod-derived schemas
// (JSONField). Narrow it for display.
function asChannelList(channels: unknown): string[] {
    return Array.isArray(channels) ? channels.filter((c): c is string => typeof c === "string") : [];
}

// =============================================================================
// Per-scope rows
// =============================================================================

function TenantRuleRow({
    rule,
    groupNameById,
    onEdit,
    onToggle,
    onDelete,
}: {
    rule: TenantRule;
    groupNameById: Map<string, string>;
    onEdit: () => void;
    onToggle: (enabled: boolean) => void;
    onDelete: () => void;
}) {
    return (
        <TableRow>
            <TableCell className="font-medium">
                <button className="text-left hover:underline" onClick={onEdit}>
                    {rule.name || <em className="text-muted-foreground">(unnamed)</em>}
                </button>
            </TableCell>
            <TableCell><EventCell eventCode={rule.event_code} /></TableCell>
            <TableCell className="max-w-[280px]"><ConditionsCell source={rule.conditions_source} eventCode={rule.event_code} /></TableCell>
            <TableCell className="max-w-[200px]">
                <RecipientSummary
                    strategy={(rule as { recipient_strategy?: string }).recipient_strategy}
                    userCount={rule.recipient_users?.length ?? 0}
                    groupIds={rule.recipient_groups ?? []}
                    groupNameById={groupNameById}
                    externalCount={0}
                />
            </TableCell>
            <TableCell><ChannelsCell channels={asChannelList(rule.channels)} /></TableCell>
            <RowActions
                enabled={rule.enabled ?? true}
                name={rule.name || "unnamed rule"}
                onToggle={onToggle}
                onEdit={onEdit}
                onDelete={onDelete}
            />
        </TableRow>
    );
}

function CustomerRuleRow({
    rule,
    groupNameById,
    companyNameById,
    onEdit,
    onToggle,
    onDelete,
}: {
    rule: CustomerRule;
    groupNameById: Map<string, string>;
    companyNameById: Map<string, string>;
    onEdit: () => void;
    onToggle: (enabled: boolean) => void;
    onDelete: () => void;
}) {
    const customerName = rule.scope_customer
        ? companyNameById.get(String(rule.scope_customer))
        : undefined;
    return (
        <TableRow>
            <TableCell className="font-medium">
                <button className="text-left hover:underline" onClick={onEdit}>
                    {rule.name || <em className="text-muted-foreground">(unnamed)</em>}
                </button>
                {customerName && (
                    <div className="text-xs text-muted-foreground mt-0.5">{customerName}</div>
                )}
            </TableCell>
            <TableCell><EventCell eventCode={rule.event_code} /></TableCell>
            <TableCell className="max-w-[280px]"><ConditionsCell source={rule.conditions_source} eventCode={rule.event_code} /></TableCell>
            <TableCell className="max-w-[200px]">
                <RecipientSummary
                    strategy={(rule as { recipient_strategy?: string }).recipient_strategy}
                    userCount={rule.recipient_users?.length ?? 0}
                    groupIds={rule.recipient_groups ?? []}
                    groupNameById={groupNameById}
                    externalCount={rule.recipient_external?.length ?? 0}
                />
            </TableCell>
            <TableCell><ChannelsCell channels={asChannelList(rule.channels)} /></TableCell>
            <RowActions
                enabled={rule.enabled ?? true}
                name={rule.name || "unnamed rule"}
                onToggle={onToggle}
                onEdit={onEdit}
                onDelete={onDelete}
            />
        </TableRow>
    );
}

function PersonalRuleRow({
    rule,
    onEdit,
    onToggle,
    onDelete,
}: {
    rule: PersonalRule;
    onEdit: () => void;
    onToggle: (enabled: boolean) => void;
    onDelete: () => void;
}) {
    return (
        <TableRow>
            <TableCell className="font-medium">
                <button className="text-left hover:underline" onClick={onEdit}>
                    {rule.name || <em className="text-muted-foreground">(unnamed)</em>}
                </button>
            </TableCell>
            <TableCell><EventCell eventCode={rule.event_code} /></TableCell>
            <TableCell className="max-w-[280px]"><ConditionsCell source={rule.conditions_source} eventCode={rule.event_code} /></TableCell>
            <TableCell className="max-w-[200px]">
                <span className="text-xs text-muted-foreground">rule owner</span>
            </TableCell>
            <TableCell><ChannelsCell channels={asChannelList(rule.channels)} /></TableCell>
            <RowActions
                enabled={rule.enabled ?? true}
                name={rule.name || "unnamed rule"}
                onToggle={onToggle}
                onEdit={onEdit}
                onDelete={onDelete}
                personal
            />
        </TableRow>
    );
}

function RecipientSummary({
    strategy,
    userCount,
    groupIds,
    groupNameById,
    externalCount,
}: {
    /** static / from_payload / union: who the rule sends to besides the picked ones. */
    strategy?: string;
    userCount: number;
    groupIds: readonly string[];
    groupNameById: Map<string, string>;
    externalCount: number;
}) {
    // A rule for the event's own people (the approver, the CAPA owner) read "none", as
    // if nobody got it (walk 2026-12-03).
    const toEventPeople = strategy === "from_payload" || strategy === "union";
    const parts: string[] = toEventPeople ? ["The people it's about"] : [];
    if (groupIds.length) {
        const names = groupIds
            .map((id) => groupNameById.get(String(id)))
            .filter((n): n is string => Boolean(n));
        if (names.length) parts.push(names.join(", "));
        else parts.push(`${groupIds.length} group(s)`);
    }
    if (userCount) parts.push(`${userCount} user(s)`);
    if (externalCount) parts.push(`${externalCount} external`);
    if (!parts.length) return <span className="text-xs text-muted-foreground">none</span>;
    return <span className="text-xs">{parts.join(" · ")}</span>;
}

// =============================================================================
// Schedules section — admin scopes only (personal lives under /profile/notifications).
// =============================================================================

const DAYS_OF_WEEK_SHORT = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

function scheduleCadenceSummary(row: TenantSchedule | CustomerSchedule): string {
    const time = (row.time_of_day ?? "").slice(0, 5);
    if (row.cadence === "weekly" && row.day_of_week !== null && row.day_of_week !== undefined) {
        return `Weekly · ${DAYS_OF_WEEK_SHORT[row.day_of_week]} ${time} ${row.timezone ?? "UTC"}`;
    }
    if (row.cadence === "monthly" && row.day_of_month) {
        return `Monthly · day ${row.day_of_month} ${time} ${row.timezone ?? "UTC"}`;
    }
    return row.cadence ?? "—";
}

function TenantSchedulesCard({ onEdit }: { onEdit: (id: string) => void }) {
    const { data, isLoading } = useTenantSchedules();
    const { data: providers } = useScheduledContentProviders();
    const update = useUpdateTenantSchedule();
    const del = useDeleteTenantSchedule();

    const providerLabelByName = useMemo(() => {
        const m = new Map<string, string>();
        for (const p of providers ?? []) m.set(p.name, p.title);
        return m;
    }, [providers]);

    return (
        <ScheduleScopeCard
            title="Staff schedules"
            description="Recurring deliveries across the organization. Goes to staff."
        >
            {renderScheduleTable({
                isLoading,
                rows: data?.results ?? [],
                renderRow: (r: TenantSchedule) => (
                    <ScheduleRow
                        key={r.id}
                        row={r}
                        providerLabel={providerLabelByName.get(r.provider_kind) ?? r.provider_kind}
                        onEdit={() => onEdit(r.id)}
                        onToggle={(enabled) =>
                            update.mutate({ id: r.id, data: { enabled } })
                        }
                        onDelete={() => del.mutate(r.id)}
                    />
                ),
            })}
        </ScheduleScopeCard>
    );
}

function CustomerSchedulesCard({ onEdit }: { onEdit: (id: string) => void }) {
    const { data, isLoading } = useCustomerSchedules();
    const { data: providers } = useScheduledContentProviders();
    const { data: companiesResp } = useRetrieveCompanies();
    const update = useUpdateCustomerSchedule();
    const del = useDeleteCustomerSchedule();

    const providerLabelByName = useMemo(() => {
        const m = new Map<string, string>();
        for (const p of providers ?? []) m.set(p.name, p.title);
        return m;
    }, [providers]);

    const companyNameById = useMemo(() => {
        const m = new Map<string, string>();
        for (const c of companiesResp?.results ?? []) m.set(String(c.id), c.name);
        return m;
    }, [companiesResp]);

    return (
        <ScheduleScopeCard
            title="Customer schedules"
            description="Recurring deliveries for one customer, such as digests to its outside contacts."
        >
            {renderScheduleTable({
                isLoading,
                rows: data?.results ?? [],
                renderRow: (r: CustomerSchedule) => (
                    <ScheduleRow
                        key={r.id}
                        row={r}
                        providerLabel={providerLabelByName.get(r.provider_kind) ?? r.provider_kind}
                        customerName={
                            r.scope_customer
                                ? companyNameById.get(String(r.scope_customer))
                                : undefined
                        }
                        onEdit={() => onEdit(r.id)}
                        onToggle={(enabled) =>
                            update.mutate({ id: r.id, data: { enabled } })
                        }
                        onDelete={() => del.mutate(r.id)}
                    />
                ),
            })}
        </ScheduleScopeCard>
    );
}

function ScheduleScopeCard({
    title,
    description,
    children,
}: {
    title: string;
    description: string;
    children: React.ReactNode;
}) {
    return (
        <Card>
            <CardHeader>
                <CardTitle className="text-lg">{title}</CardTitle>
                <CardDescription>{description}</CardDescription>
            </CardHeader>
            <CardContent>{children}</CardContent>
        </Card>
    );
}

function renderScheduleTable<T extends { id: string }>({
    isLoading,
    rows,
    renderRow,
}: {
    isLoading: boolean;
    rows: T[];
    renderRow: (row: T) => React.ReactNode;
}) {
    if (isLoading) {
        return <p className="text-sm text-muted-foreground py-8 text-center">Loading…</p>;
    }
    if (rows.length === 0) {
        return (
            <p className="text-sm text-muted-foreground py-8 text-center">
                No schedules here yet.
            </p>
        );
    }
    return (
        <Table>
            <TableHeader>
                <TableRow>
                    <TableHead>Name</TableHead>
                    <TableHead>Report</TableHead>
                    <TableHead>Cadence</TableHead>
                    <TableHead>Channels</TableHead>
                    <TableHead>Active</TableHead>
                    <TableHead />
                </TableRow>
            </TableHeader>
            <TableBody>{rows.map(renderRow)}</TableBody>
        </Table>
    );
}

function ScheduleRow({
    row,
    providerLabel,
    customerName,
    onEdit,
    onToggle,
    onDelete,
}: {
    row: TenantSchedule | CustomerSchedule;
    providerLabel: string;
    customerName?: string;
    onEdit: () => void;
    onToggle: (enabled: boolean) => void;
    onDelete: () => void;
}) {
    const channels = asChannelList(row.channels);
    // As RowActions: tenant/customer schedules are tenant configuration.
    const { has } = usePermissionSet();
    const mayChange = has("change_notificationschedule");
    const mayDelete = has("delete_notificationschedule");
    return (
        <TableRow>
            <TableCell className="font-medium">
                <button className="text-left hover:underline" onClick={onEdit}>
                    {row.name || <em className="text-muted-foreground">(unnamed)</em>}
                </button>
                {customerName && (
                    <div className="text-xs text-muted-foreground mt-0.5">{customerName}</div>
                )}
            </TableCell>
            <TableCell><Badge variant="outline">{providerLabel}</Badge></TableCell>
            <TableCell className="text-xs">{scheduleCadenceSummary(row)}</TableCell>
            <TableCell>
                <div className="flex gap-1">
                    {channels.includes("email") && <Badge variant="secondary">Email</Badge>}
                </div>
            </TableCell>
            <TableCell>
                <Switch checked={row.enabled ?? true} onCheckedChange={onToggle} disabled={!mayChange}
                    aria-label={`Active: ${row.name || "unnamed schedule"}`} />
            </TableCell>
            <TableCell className="whitespace-nowrap text-right">
                {mayChange && (
                    <Button size="icon" variant="ghost" aria-label={`Edit ${row.name || "unnamed schedule"}`} onClick={onEdit}>
                        <Pencil className="h-4 w-4" />
                    </Button>
                )}
                {mayDelete && (
                    <Button size="icon" variant="ghost" aria-label={`Delete ${row.name || "unnamed schedule"}`} onClick={onDelete}>
                        <Trash2 className="h-4 w-4" />
                    </Button>
                )}
            </TableCell>
        </TableRow>
    );
}

export default NotificationRulesPage;