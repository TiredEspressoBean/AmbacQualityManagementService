import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { Link } from "@tanstack/react-router";
import { toast } from "sonner";
import { ArrowLeft, Building2, Upload, X, Loader2, Plus, Globe } from "lucide-react";
import { useMemo, useRef, useState, useEffect } from "react";

import { useTenantSettings } from "@/hooks/useTenantSettings";
import { useUpdateTenantSettings } from "@/hooks/useUpdateTenantSettings";
import { useUploadTenantLogo, useDeleteTenantLogo } from "@/hooks/useUploadTenantLogo";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Switch } from "@/components/ui/switch";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import {
    Form,
    FormControl,
    FormDescription,
    FormField,
    FormItem,
    FormLabel,
    FormMessage,
} from "@/components/ui/form";
import {
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
} from "@/components/ui/select";
import { Badge } from "@/components/ui/badge";
import { useTenant } from "@/hooks/useTenant";
import { RegenerateDemoCard } from "./RegenerateDemoCard";
import { isForbidden } from "@/lib/api/describeApiError";

const TIMEZONES = [
    { value: "UTC", label: "UTC" },
    { value: "America/New_York", label: "Eastern Time (US)" },
    { value: "America/Chicago", label: "Central Time (US)" },
    { value: "America/Denver", label: "Mountain Time (US)" },
    { value: "America/Los_Angeles", label: "Pacific Time (US)" },
    { value: "America/Phoenix", label: "Arizona (US)" },
    { value: "America/Anchorage", label: "Alaska (US)" },
    { value: "Pacific/Honolulu", label: "Hawaii (US)" },
    { value: "Europe/London", label: "London (UK)" },
    { value: "Europe/Paris", label: "Paris (EU)" },
    { value: "Europe/Berlin", label: "Berlin (EU)" },
    { value: "Asia/Tokyo", label: "Tokyo (Japan)" },
    { value: "Asia/Shanghai", label: "Shanghai (China)" },
    { value: "Asia/Singapore", label: "Singapore" },
    { value: "Australia/Sydney", label: "Sydney (Australia)" },
];

const formSchema = z.object({
    name: z.string().min(1, "Organization name is required").max(100),
    contact_email: z.string().email("Invalid email").or(z.literal("")),
    contact_phone: z.string().max(30).optional(),
    website: z.string().url("Invalid URL").or(z.literal("")),
    address: z.string().max(500).optional(),
    default_timezone: z.string(),
    change_control_mode: z.enum(["SIMPLIFIED", "REGULATED"]),
    // Receiving: how far over the ordered quantity a delivery may be before the clerk has
    // to accept the overage. Blank = no limit. Kept in Tenant.settings.
    over_receipt_tolerance_pct: z.string().regex(/^(\d+(\.\d+)?)?$/, "A percentage, or blank for no limit"),
    // How long a received lot may wait (held, or for inspection) before it's overdue on
    // "Needs you". A Tenant column, sent as-is.
    receiving_grace_days: z.coerce.number().int().min(0, "0 or more days").max(365, "365 days at most"),
    // System-use notice shown at sign-in; blank shows nothing. Kept in Tenant.settings.
    sign_in_notice: z.string().max(4000),
    sign_in_notice_requires_ack: z.boolean(),
    // ABC cycle counting (services/mes/count_cadence): how often each class is counted,
    // and how far a count may differ and still count as accurate. Kept in
    // Tenant.settings.cycle_count.
    cc_interval_A: z.string().regex(/^\d+$/, "Whole days"), cc_interval_B: z.string().regex(/^\d+$/, "Whole days"), cc_interval_C: z.string().regex(/^\d+$/, "Whole days"),
    cc_tolerance_A: z.string().regex(/^\d+(\.\d+)?$/, "A number"), cc_tolerance_B: z.string().regex(/^\d+(\.\d+)?$/, "A number"), cc_tolerance_C: z.string().regex(/^\d+(\.\d+)?$/, "A number"),
    cc_tolerance_units: z.string().regex(/^\d+(\.\d+)?$/, "A number"),
});

type FormValues = z.infer<typeof formSchema>;

type CycleCountSettings = {
    interval_days?: Partial<Record<"A" | "B" | "C", number>>;
    tolerance_pct?: Partial<Record<"A" | "B" | "C", number>>;
    tolerance_units?: number;
};

/** The form's cycle-count fields from what's saved, the common defaults filling gaps
 *  (A monthly, B quarterly, C yearly; ±1 / 3 / 5 %) — the same the server falls back to. */
function cycleCountDefaults(cc: CycleCountSettings | undefined) {
    const i = { A: 30, B: 90, C: 365, ...(cc?.interval_days ?? {}) };
    const t = { A: 1, B: 3, C: 5, ...(cc?.tolerance_pct ?? {}) };
    return {
        cc_interval_A: String(i.A), cc_interval_B: String(i.B), cc_interval_C: String(i.C),
        cc_tolerance_A: String(t.A), cc_tolerance_B: String(t.B), cc_tolerance_C: String(t.C),
        cc_tolerance_units: String(cc?.tolerance_units ?? 0),
    };
}

/** Mounts the form only once the settings are loaded: useForm reads defaultValues on
 *  its first call alone, so on a cold load the fields started undefined and went
 *  uncontrolled → controlled however the values were passed (walk 2026-12-03). The
 *  body's own useTenantSettings() then reads the cache on its first render. */
export function OrganizationSettingsPage() {
    const { data: settings, isError, error, refetch, isFetching } = useTenantSettings({
        meta: { suppressGlobalError: true }, // the page says what went wrong, below
    });
    // The error is handled here, never by mounting the form: a query with no data goes
    // back to pending when it refetches, so mounting the form on error (whose new
    // observer refetched on mount) swapped it out for the skeleton, failed, mounted it
    // again — an unbounded request loop on a 403 (walk 2026-12-03).
    if (!settings && isError) {
        return (
            <div className="container mx-auto max-w-2xl p-6">
                <div className="py-12 text-center">
                    {isForbidden(error) ? (
                        <>
                            <p className="font-medium">You don&rsquo;t have access to organization settings</p>
                            <p className="mt-1 text-sm text-muted-foreground">
                                They&rsquo;re managed by a tenant administrator.
                            </p>
                        </>
                    ) : (
                        <>
                            <p className="text-destructive">Couldn&rsquo;t load organization settings</p>
                            <Button variant="outline" className="mt-4" disabled={isFetching} onClick={() => refetch()}>
                                Try again
                            </Button>
                        </>
                    )}
                </div>
            </div>
        );
    }
    if (!settings) {
        return (
            <div className="container mx-auto max-w-6xl space-y-4 p-6">
                <Skeleton className="h-10 w-72" />
                <div className="grid gap-6 lg:grid-cols-2">
                    <Skeleton className="h-96 w-full" />
                    <Skeleton className="h-96 w-full" />
                </div>
            </div>
        );
    }
    return <OrganizationSettingsBody />;
}

function OrganizationSettingsBody() {
    // Same meta as the page's: a query's meta comes from its last observer, so without
    // it a background refetch here would toast what the page already says.
    const { data: settings, isLoading, isError } = useTenantSettings({ meta: { suppressGlobalError: true } });
    const updateSettings = useUpdateTenantSettings();
    const uploadLogo = useUploadTenantLogo();
    const deleteLogo = useDeleteTenantLogo();
    const fileInputRef = useRef<HTMLInputElement>(null);
    const [logoPreview, setLogoPreview] = useState<string | null>(null);
    const [allowedDomains, setAllowedDomains] = useState<string[]>([]);
    const [newDomain, setNewDomain] = useState("");
    const [domainsChanged, setDomainsChanged] = useState(false);

    // Sync allowed domains from server
    useEffect(() => {
        if (settings?.allowed_domains) {
            setAllowedDomains(settings.allowed_domains);
        }
    }, [settings?.allowed_domains]);

    // Built once per load and passed as defaultValues too: RHF applies `values` in an
    // effect after the first render, so fields first rendered undefined and went
    // uncontrolled → controlled (and a Radix Select may blank on that switch).
    const loadedValues = useMemo<FormValues | undefined>(() => settings ? {
            name: settings.name,
            contact_email: settings.contact_email || "",
            contact_phone: settings.contact_phone || "",
            website: settings.website || "",
            address: settings.address || "",
            default_timezone: settings.default_timezone || "UTC",
            change_control_mode:
                ((settings as { change_control_mode?: string }).change_control_mode === "REGULATED"
                    ? "REGULATED"
                    : "SIMPLIFIED") as "SIMPLIFIED" | "REGULATED",
            receiving_grace_days: (settings as { receiving_grace_days?: number }).receiving_grace_days ?? 1,
            over_receipt_tolerance_pct: (() => {
                const v = (settings.settings as { over_receipt_tolerance_pct?: number | null } | undefined)?.over_receipt_tolerance_pct;
                return v == null ? "" : String(v);
            })(),
            sign_in_notice: (settings.settings as { sign_in_notice?: string } | undefined)?.sign_in_notice ?? "",
            sign_in_notice_requires_ack: !!(settings.settings as { sign_in_notice_requires_ack?: boolean } | undefined)?.sign_in_notice_requires_ack,
            ...cycleCountDefaults((settings.settings as { cycle_count?: CycleCountSettings } | undefined)?.cycle_count),
        } : undefined, [settings]);
    const form = useForm<FormValues>({
        resolver: zodResolver(formSchema),
        defaultValues: loadedValues,
        values: loadedValues,
    });

    const onSubmit = async (values: FormValues) => {
        try {
            const {
                over_receipt_tolerance_pct, sign_in_notice, sign_in_notice_requires_ack,
                cc_interval_A, cc_interval_B, cc_interval_C, cc_tolerance_A, cc_tolerance_B, cc_tolerance_C,
                cc_tolerance_units, ...rest
            } = values;
            await updateSettings.mutateAsync({
                ...rest,
                // Blank → null: the generated body schema validates these as email/URL,
                // so "" is refused client-side and the save never left the page.
                contact_email: rest.contact_email || null,
                website: rest.website || null,
                contact_phone: rest.contact_phone || null,
                address: rest.address || null,
                settings: {
                    over_receipt_tolerance_pct: over_receipt_tolerance_pct === "" ? null : Number(over_receipt_tolerance_pct),
                    sign_in_notice: sign_in_notice.trim(),
                    sign_in_notice_requires_ack,
                    cycle_count: {
                        interval_days: { A: Number(cc_interval_A), B: Number(cc_interval_B), C: Number(cc_interval_C) },
                        tolerance_pct: { A: Number(cc_tolerance_A), B: Number(cc_tolerance_B), C: Number(cc_tolerance_C) },
                        tolerance_units: Number(cc_tolerance_units),
                    },
                },
            });
            toast.success("Organization settings updated");
        } catch (error) {
            toast.error(error instanceof Error ? error.message : "Failed to update settings");
        }
    };

    const handleLogoSelect = async (event: React.ChangeEvent<HTMLInputElement>) => {
        const file = event.target.files?.[0];
        if (!file) return;

        // Validate file type
        if (!file.type.startsWith("image/")) {
            toast.error("Please select an image file");
            return;
        }

        // Validate file size (max 2MB)
        if (file.size > 2 * 1024 * 1024) {
            toast.error("Image must be less than 2MB");
            return;
        }

        // Show preview
        const reader = new FileReader();
        reader.onload = (e) => setLogoPreview(e.target?.result as string);
        reader.readAsDataURL(file);

        try {
            await uploadLogo.mutateAsync(file);
            toast.success("Logo uploaded successfully");
            setLogoPreview(null);
        } catch (error) {
            toast.error(error instanceof Error ? error.message : "Failed to upload logo");
            setLogoPreview(null);
        }

        // Reset file input
        if (fileInputRef.current) {
            fileInputRef.current.value = "";
        }
    };

    const handleLogoDelete = async () => {
        try {
            await deleteLogo.mutateAsync();
            toast.success("Logo removed");
        } catch (error) {
            toast.error(error instanceof Error ? error.message : "Failed to remove logo");
        }
    };

    const handleAddDomain = () => {
        const domain = newDomain.trim().toLowerCase();
        if (!domain) return;

        // Basic domain validation
        const domainRegex = /^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*\.[a-z]{2,}$/;
        if (!domainRegex.test(domain)) {
            toast.error("Please enter a valid domain (e.g., example.com)");
            return;
        }

        if (allowedDomains.includes(domain)) {
            toast.error("Domain already added");
            return;
        }

        setAllowedDomains([...allowedDomains, domain]);
        setNewDomain("");
        setDomainsChanged(true);
    };

    const handleRemoveDomain = (domain: string) => {
        setAllowedDomains(allowedDomains.filter(d => d !== domain));
        setDomainsChanged(true);
    };

    const handleSaveDomains = async () => {
        try {
            await updateSettings.mutateAsync({ allowed_domains: allowedDomains });
            toast.success("SSO domains updated");
            setDomainsChanged(false);
        } catch (error) {
            toast.error(error instanceof Error ? error.message : "Failed to update SSO domains");
        }
    };

    if (isError) {
        return (
            <div className="container mx-auto p-6 max-w-2xl">
                <div className="text-center py-12">
                    <p className="text-destructive">Failed to load organization settings</p>
                    <Button variant="outline" className="mt-4" onClick={() => window.location.reload()}>
                        Retry
                    </Button>
                </div>
            </div>
        );
    }

    const currentLogoUrl = logoPreview || settings?.logo_url;
    const ssoCard = (
        <SsoDomainsCard isLoading={isLoading} allowedDomains={allowedDomains} newDomain={newDomain}
            setNewDomain={setNewDomain} handleAddDomain={handleAddDomain} handleRemoveDomain={handleRemoveDomain}
            domainsChanged={domainsChanged} handleSaveDomains={handleSaveDomains} saving={updateSettings.isPending} />
    );

    return (
        // Two columns at laptop width: one narrow column ran ~2,900px tall (walk 12/02).
        <div className="container mx-auto p-6 max-w-6xl">
            {/* Header */}
            <div className="mb-6">
                <Link to="/settings" className="inline-flex items-center text-sm text-muted-foreground hover:text-foreground mb-4">
                    <ArrowLeft className="h-4 w-4 mr-1" />
                    Back to Settings
                </Link>
                <div className="flex items-center gap-3">
                    <div className="flex h-10 w-10 items-center justify-center rounded-lg bg-primary/10">
                        <Building2 className="h-5 w-5 text-primary" />
                    </div>
                    <div>
                        <h1 className="text-2xl font-bold">Organization Settings</h1>
                        <p className="text-muted-foreground text-sm">
                            Manage your organization's profile and contact information
                        </p>
                    </div>
                </div>
            </div>

            {/* One form across both columns: the fields register with the provider, and
                Save submits the form by id, so the identity and operations cards can sit
                apart without nesting every card in a <form>. */}
            <Form {...form}>
            <div className="grid gap-6 lg:grid-cols-2 lg:items-start">
            <div className="space-y-6">
            {/* Quick links to related admin surfaces */}
            <Card>
                <CardHeader>
                    <CardTitle className="text-lg">Manage Users</CardTitle>
                    <CardDescription>
                        Invite, deactivate, and assign groups for users in this organization.
                    </CardDescription>
                </CardHeader>
                <CardContent>
                    <Link
                        to="/admin/users"
                        className="inline-flex items-center text-sm font-medium link"
                    >
                        Go to User Management →
                    </Link>
                </CardContent>
            </Card>

            {/* Logo Section */}
            <Card>
                <CardHeader>
                    <CardTitle className="text-lg">Organization Logo</CardTitle>
                    <CardDescription>
                        Upload your organization's logo. Recommended size: 200x200 pixels.
                    </CardDescription>
                </CardHeader>
                <CardContent>
                    <div className="flex items-center gap-6">
                        {isLoading ? (
                            <Skeleton className="h-20 w-20 rounded-lg" />
                        ) : currentLogoUrl ? (
                            <div className="relative">
                                <img
                                    src={currentLogoUrl}
                                    alt="Organization logo"
                                    className="h-20 w-20 rounded-lg object-contain border"
                                />
                                {(uploadLogo.isPending || deleteLogo.isPending) && (
                                    <div className="absolute inset-0 flex items-center justify-center bg-background/80 rounded-lg">
                                        <Loader2 className="h-6 w-6 animate-spin" />
                                    </div>
                                )}
                            </div>
                        ) : (
                            <div className="h-20 w-20 rounded-lg border-2 border-dashed flex items-center justify-center text-muted-foreground">
                                <Building2 className="h-8 w-8" />
                            </div>
                        )}
                        <div className="flex flex-col gap-2">
                            <input
                                ref={fileInputRef}
                                type="file"
                                accept="image/*"
                                onChange={handleLogoSelect}
                                className="hidden"
                            />
                            <Button
                                type="button"
                                variant="outline"
                                size="sm"
                                onClick={() => fileInputRef.current?.click()}
                                disabled={uploadLogo.isPending || deleteLogo.isPending}
                            >
                                <Upload className="h-4 w-4 mr-2" />
                                {currentLogoUrl ? "Change Logo" : "Upload Logo"}
                            </Button>
                            {settings?.logo_url && (
                                <Button
                                    type="button"
                                    variant="ghost"
                                    size="sm"
                                    onClick={handleLogoDelete}
                                    disabled={uploadLogo.isPending || deleteLogo.isPending}
                                    className="text-destructive hover:text-destructive"
                                >
                                    <X className="h-4 w-4 mr-2" />
                                    Remove Logo
                                </Button>
                            )}
                        </div>
                    </div>
                </CardContent>
            </Card>

            {/* Who the organization is: what reports and documents print. */}
            <Card>
                <CardHeader>
                    <CardTitle className="text-lg">Organization details</CardTitle>
                    <CardDescription>
                        This information may be displayed on reports and documents.
                    </CardDescription>
                </CardHeader>
                <CardContent>
                    {/* On the data, not the loading flag: fields mounted before the
                        settings arrived went uncontrolled → controlled, and a Radix
                        Select can blank its value on that switch. */}
                    {!settings ? (
                        <div className="space-y-4">
                            <Skeleton className="h-10 w-full" />
                            <Skeleton className="h-10 w-full" />
                            <Skeleton className="h-10 w-full" />
                            <Skeleton className="h-20 w-full" />
                        </div>
                    ) : (
                            <div className="space-y-6">
                                <FormField
                                    control={form.control}
                                    name="name"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel>Organization Name *</FormLabel>
                                            <FormControl>
                                                <Input placeholder="Acme Manufacturing" {...field} />
                                            </FormControl>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />

                                <div className="grid gap-4 sm:grid-cols-2">
                                    <FormField
                                        control={form.control}
                                        name="contact_email"
                                        render={({ field }) => (
                                            <FormItem>
                                                <FormLabel>Contact Email</FormLabel>
                                                <FormControl>
                                                    <Input type="email" placeholder="contact@example.com" {...field} />
                                                </FormControl>
                                                <FormMessage />
                                            </FormItem>
                                        )}
                                    />

                                    <FormField
                                        control={form.control}
                                        name="contact_phone"
                                        render={({ field }) => (
                                            <FormItem>
                                                <FormLabel>Contact Phone</FormLabel>
                                                <FormControl>
                                                    <Input type="tel" placeholder="+1 (555) 123-4567" {...field} />
                                                </FormControl>
                                                <FormMessage />
                                            </FormItem>
                                        )}
                                    />
                                </div>

                                <FormField
                                    control={form.control}
                                    name="website"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel>Website</FormLabel>
                                            <FormControl>
                                                <Input type="url" placeholder="https://www.example.com" {...field} />
                                            </FormControl>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />

                                <FormField
                                    control={form.control}
                                    name="address"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel>Address</FormLabel>
                                            <FormControl>
                                                <Textarea
                                                    placeholder="123 Main St&#10;City, State 12345&#10;Country"
                                                    rows={3}
                                                    {...field}
                                                />
                                            </FormControl>
                                            <FormDescription>
                                                Full mailing address for your organization
                                            </FormDescription>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />
                            </div>
                    )}
                </CardContent>
            </Card>
            {ssoCard}
            </div>

            {/* How the shop runs: settings that change behaviour, apart from the
                letterhead details beside them. */}
            <Card>
                <CardHeader>
                    <CardTitle className="text-lg">Operations</CardTitle>
                    <CardDescription>
                        How the shop runs: its clock, change control, receiving, cycle counting and sign-in.
                    </CardDescription>
                </CardHeader>
                <CardContent>
                    {/* On the data, not the loading flag: fields mounted before the
                        settings arrived went uncontrolled → controlled, and a Radix
                        Select can blank its value on that switch. */}
                    {!settings ? (
                        <div className="space-y-4">
                            <Skeleton className="h-10 w-full" />
                            <Skeleton className="h-10 w-full" />
                            <Skeleton className="h-20 w-full" />
                        </div>
                    ) : (
                            <div className="space-y-6">
                                <FormField
                                    control={form.control}
                                    name="default_timezone"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel>Shop floor timezone</FormLabel>
                                            <Select onValueChange={field.onChange} value={field.value}>
                                                <FormControl>
                                                    <SelectTrigger>
                                                        <SelectValue placeholder="Select timezone" />
                                                    </SelectTrigger>
                                                </FormControl>
                                                <SelectContent>
                                                    {TIMEZONES.map((tz) => (
                                                        <SelectItem key={tz.value} value={tz.value}>
                                                            {tz.label}
                                                        </SelectItem>
                                                    ))}
                                                </SelectContent>
                                            </Select>
                                            <FormDescription>
                                                The clock your shifts are set by. A shift
                                                starting at 06:00 means 06:00 here — working
                                                hours, breaks and overtime are all resolved
                                                against this zone, so the schedule shades the
                                                right hours and the right days.
                                            </FormDescription>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />

                                <FormField
                                    control={form.control}
                                    name="change_control_mode"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel>Change Control Mode</FormLabel>
                                            <Select
                                                key={`ccm-${field.value ?? "empty"}`}
                                                onValueChange={field.onChange}
                                                value={field.value}
                                                defaultValue={field.value}
                                            >
                                                <FormControl>
                                                    <SelectTrigger>
                                                        <SelectValue placeholder="Select mode" />
                                                    </SelectTrigger>
                                                </FormControl>
                                                <SelectContent>
                                                    <SelectItem value="SIMPLIFIED">
                                                        Simplified — single-approver flow (ISO 9001)
                                                    </SelectItem>
                                                    <SelectItem value="REGULATED">
                                                        Regulated — signature-gated flow (IATF 16949 / AS9100D)
                                                    </SelectItem>
                                                </SelectContent>
                                            </Select>
                                            <FormDescription>
                                                Simplified: approving a process change request
                                                auto-approves the change order, and the change notice
                                                releases automatically at implementation. Regulated:
                                                every change request and change order requires its own
                                                round of collected signatures, with separation of duties
                                                — the person who authors a change order cannot approve
                                                it, and the person who approves it cannot release the
                                                notice. Applies to actions taken after the switch; open
                                                changes continue under the mode at their next action.
                                            </FormDescription>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />

                                <FormField
                                    control={form.control}
                                    name="over_receipt_tolerance_pct"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel>Over-receipt tolerance (%)</FormLabel>
                                            <FormControl>
                                                <Input className="w-32" inputMode="decimal" placeholder="No limit" {...field} />
                                            </FormControl>
                                            <FormDescription>
                                                How much more than the ordered quantity a delivery may be before
                                                the receiving clerk has to accept the overage on purpose. Blank:
                                                any overage is taken and simply recorded.
                                            </FormDescription>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />

                                <FormField
                                    control={form.control}
                                    name="receiving_grace_days"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel>Receiving grace (days)</FormLabel>
                                            <FormControl>
                                                <Input className="w-32" type="number" min={0} max={365} {...field} />
                                            </FormControl>
                                            <FormDescription>
                                                How long a received lot may wait — on hold, or for inspection —
                                                before it shows as overdue on people's "Needs you".
                                            </FormDescription>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />

                                <div className="space-y-2 rounded-md border p-3">
                                    <div>
                                        <div className="text-sm font-medium">Cycle counting (ABC)</div>
                                        <p className="text-xs text-muted-foreground">
                                            How often each class of item is counted, and how far a count may
                                            differ from the record and still count as accurate (the larger of the
                                            percentage and the units). A count outside tolerance is flagged for a
                                            recount; applying it anyway needs a note. Materials and part types
                                            carry their class; everything starts as C.
                                        </p>
                                    </div>
                                    <div className="grid grid-cols-[auto_repeat(3,minmax(0,6rem))] items-center gap-2 text-sm">
                                        <span />
                                        <span className="text-xs font-medium text-muted-foreground">A</span>
                                        <span className="text-xs font-medium text-muted-foreground">B</span>
                                        <span className="text-xs font-medium text-muted-foreground">C</span>
                                        {/* The form's label size, not a step smaller. */}
                                        <span className="text-sm">Count every (days)</span>
                                        {(["A", "B", "C"] as const).map((c) => (
                                            <FormField key={`i${c}`} control={form.control} name={`cc_interval_${c}` as const}
                                                render={({ field }) => (
                                                    <FormItem><FormControl><Input inputMode="numeric" aria-label={`Class ${c} interval in days`} {...field} /></FormControl><FormMessage /></FormItem>
                                                )} />
                                        ))}
                                        <span className="text-sm">Tolerance (%)</span>
                                        {(["A", "B", "C"] as const).map((c) => (
                                            <FormField key={`t${c}`} control={form.control} name={`cc_tolerance_${c}` as const}
                                                render={({ field }) => (
                                                    <FormItem><FormControl><Input inputMode="decimal" aria-label={`Class ${c} tolerance percent`} {...field} /></FormControl><FormMessage /></FormItem>
                                                )} />
                                        ))}
                                    </div>
                                    <FormField control={form.control} name="cc_tolerance_units"
                                        render={({ field }) => (
                                            <FormItem>
                                                <FormLabel>At least (units)</FormLabel>
                                                <FormControl><Input className="w-32" inputMode="decimal" {...field} /></FormControl>
                                                <FormDescription>
                                                    A difference this small is always within tolerance — so a bin of
                                                    three isn&rsquo;t failed for being one out. 0: percentage only.
                                                </FormDescription>
                                                <FormMessage />
                                            </FormItem>
                                        )} />
                                </div>

                                <FormField
                                    control={form.control}
                                    name="sign_in_notice"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel>Sign-in notice</FormLabel>
                                            <FormControl>
                                                <Textarea rows={4} placeholder="No notice" {...field} />
                                            </FormControl>
                                            <FormDescription>
                                                Text shown on the sign-in page before anyone signs in — a
                                                system-use notice, for example. Blank: nothing is shown.
                                            </FormDescription>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />

                                <FormField
                                    control={form.control}
                                    name="sign_in_notice_requires_ack"
                                    render={({ field }) => (
                                        <FormItem className="flex items-start gap-3 space-y-0">
                                            <FormControl>
                                                <Switch
                                                    checked={field.value}
                                                    onCheckedChange={field.onChange}
                                                    disabled={!form.watch("sign_in_notice")?.trim()}
                                                />
                                            </FormControl>
                                            <div className="grid gap-1">
                                                <FormLabel>Require acknowledgement to sign in</FormLabel>
                                                <FormDescription>
                                                    Sign-in stays disabled until the person ticks "I acknowledge
                                                    this notice". Each acknowledged sign-in is recorded in the
                                                    access log with who and when.
                                                </FormDescription>
                                            </div>
                                        </FormItem>
                                    )}
                                />

                            </div>
                    )}
                </CardContent>
            </Card>
            </div>
            {/* Saves both cards' fields; the form wraps only the button so the cards
                (and the logo / SSO buttons in them) aren't inside it. */}
            <form id="org-settings-form" onSubmit={form.handleSubmit(onSubmit)}
                className="mt-6 flex justify-end">
                <Button type="submit" disabled={updateSettings.isPending || !settings}>
                    {updateSettings.isPending && (
                        <Loader2 className="h-4 w-4 mr-2 animate-spin" />
                    )}
                    Save changes
                </Button>
            </form>
            </Form>

            {/* Danger zone, last: wiping the demo data sat first on the page. */}
            <DemoToolsSection />
        </div>
    );
}

/** SSO allowed domains: saved on their own, outside the settings form. */
function SsoDomainsCard({ isLoading, allowedDomains, newDomain, setNewDomain, handleAddDomain,
    handleRemoveDomain, domainsChanged, handleSaveDomains, saving }: {
    isLoading: boolean; allowedDomains: string[]; newDomain: string; setNewDomain: (v: string) => void;
    handleAddDomain: () => void; handleRemoveDomain: (d: string) => void; domainsChanged: boolean;
    handleSaveDomains: () => void; saving: boolean;
}) {
    return (
            <Card>
                <CardHeader>
                    <CardTitle className="text-lg flex items-center gap-2">
                        <Globe className="h-5 w-5" />
                        SSO Allowed Domains
                    </CardTitle>
                    <CardDescription>
                        Your organisation's email domains, for reference. Microsoft sign-in doesn't add anyone by their email domain: new people join by invitation.
                    </CardDescription>
                </CardHeader>
                <CardContent>
                    {isLoading ? (
                        <div className="space-y-2">
                            <Skeleton className="h-10 w-full" />
                            <Skeleton className="h-8 w-24" />
                        </div>
                    ) : (
                        <div className="space-y-4">
                            {/* Current domains */}
                            {allowedDomains.length > 0 ? (
                                <div className="flex flex-wrap gap-2">
                                    {allowedDomains.map((domain) => (
                                        <Badge key={domain} variant="secondary" className="text-sm py-1 px-3">
                                            {domain}
                                            <button
                                                type="button"
                                                aria-label={`Remove ${domain}`}
                                                onClick={() => handleRemoveDomain(domain)}
                                                className="ml-2 hover:text-destructive"
                                            >
                                                <X className="h-3 w-3" />
                                            </button>
                                        </Badge>
                                    ))}
                                </div>
                            ) : (
                                <p className="text-sm text-muted-foreground">
                                    No domains configured. SSO users will create new organizations unless invited.
                                </p>
                            )}

                            {/* Add domain input */}
                            <div className="flex gap-2">
                                <Input
                                    placeholder="example.com"
                                    value={newDomain}
                                    onChange={(e) => setNewDomain(e.target.value)}
                                    onKeyDown={(e) => {
                                        if (e.key === "Enter") {
                                            e.preventDefault();
                                            handleAddDomain();
                                        }
                                    }}
                                    className="max-w-xs"
                                />
                                <Button
                                    type="button"
                                    variant="outline"
                                    onClick={handleAddDomain}
                                >
                                    <Plus className="h-4 w-4 mr-1" />
                                    Add
                                </Button>
                            </div>

                            {/* Save button (only show if changes made) */}
                            {domainsChanged && (
                                <div className="flex justify-end pt-2">
                                    <Button
                                        type="button"
                                        onClick={handleSaveDomains}
                                        disabled={saving}
                                    >
                                        {saving && (
                                            <Loader2 className="h-4 w-4 mr-2 animate-spin" />
                                        )}
                                        Save domain changes
                                    </Button>
                                </div>
                            )}
                        </div>
                    )}
                </CardContent>
            </Card>
    );
}

/** Renders demo-tenant tools only when the current tenant is the demo
 *  tenant. Gates on slug='demo' to match the backend (and because the
 *  Tenant.is_demo flag in the schema isn't currently populated on the
 *  seed row). If is_demo starts getting set, this could relax to either. */
function DemoToolsSection() {
    const { data } = useTenant();
    if (data?.tenant?.slug !== "demo") return null;
    return <RegenerateDemoCard />;
}
