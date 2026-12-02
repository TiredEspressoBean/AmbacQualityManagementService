import { useEffect, useRef, useState } from "react";
import { useNavigate, Link } from "@tanstack/react-router";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { api } from "@/lib/api/generated";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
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
import { useRetrievePartTypes } from "@/hooks/useRetrievePartTypes";
import { useRetrieveCompanies } from "@/hooks/useRetrieveCompanies";
import { CoreOrderSelect, ORDER_NONE } from "@/components/reman/CoreOrderSelect";
import { DatePicker } from "@/components/ui/date-picker";
import { ArrowLeft, Loader2, Package } from "lucide-react";
import { toast } from "sonner";
import { matchKey } from "@/lib/query-filters";
import { todayLocal } from "@/lib/date-only";

const formSchema = z.object({
    // Blank: one is assigned (CORE-<year>-####), as the API does for every receipt.
    core_number: z.string().optional(),
    serial_number: z.string().optional(),
    core_type: z.string().min(1, "Core type is required"),
    received_date: z.string().min(1, "Received date is required"),
    customer: z.string().optional(),
    source_type: z.enum(["CUSTOMER_RETURN", "PURCHASED", "WARRANTY", "TRADE_IN"]),
    source_reference: z.string().optional(),
    condition_grade: z.enum(["A", "B", "C", "SCRAP"]),
    fulfilment_mode: z.enum(["EXCHANGE", "REPAIR_RETURN"]),
    order: z.string().optional(),
    condition_notes: z.string().optional(),
    core_credit_value: z.string().optional(),
}).refine((d) => d.fulfilment_mode !== "REPAIR_RETURN" || (!!d.order && d.order !== ORDER_NONE), {
    path: ["order"],
    message: "A unit going back to the customer is repaired against one of their orders — pick it",
});

type FormData = z.infer<typeof formSchema>;

export function CoreReceiveFormPage() {
    const navigate = useNavigate();
    const queryClient = useQueryClient();
    const [isSubmitting, setIsSubmitting] = useState(false);

    // Fetch part types for core type dropdown
    const { data: partTypesData } = useRetrievePartTypes({ limit: 100 });
    const partTypes = partTypesData?.results ?? [];


    const form = useForm<FormData>({
        resolver: zodResolver(formSchema),
        defaultValues: {
            core_number: "",
            serial_number: "",
            core_type: "",
            // The local date; the UTC one is tomorrow by evening.
            received_date: todayLocal(),
            customer: "__none__",
            source_type: "CUSTOMER_RETURN",
            source_reference: "",
            condition_grade: "B",
            fulfilment_mode: "EXCHANGE",
            order: ORDER_NONE,
            condition_notes: "",
            core_credit_value: "",
        },
    });

    // Who a core can come from follows how it came: a purchased core was bought from a
    // supplier (a core broker); every other source is a customer's own unit. Offering
    // supplier-only companies as a customer would let their arrangement drive the
    // exchange / repair-and-return default — and a customer's parts into harvest.
    const purchased = form.watch("source_type") === "PURCHASED";
    const { data: companiesData } = useRetrieveCompanies(
        purchased ? { limit: 200, is_supplier: true } : { limit: 200, is_customer: true },
    );
    const customers = companiesData?.results ?? [];

    const selectedCustomerId = form.watch("customer");
    const mode = form.watch("fulfilment_mode");
    // An order belongs to one customer: re-picking the customer drops it.
    useEffect(() => { form.setValue("order", ORDER_NONE); }, [selectedCustomerId, form]);
    // A pick that the new source type no longer offers is dropped rather than kept
    // invisibly. Only once the list has loaded, so a pending fetch doesn't clear it.
    useEffect(() => {
        if (!companiesData || selectedCustomerId === "__none__") return;
        if (!customers.some((c: { id: string }) => c.id === selectedCustomerId)) {
            form.setValue("customer", "__none__");
        }
    }, [companiesData, customers, selectedCustomerId, form]);
    const touchedMode = useRef(false);
    // Narrowed explicitly, because the field is `blank=True` as well as nullable: the
    // API can send "" and `??` would let it through as if it were a real arrangement.
    // Blank and null both mean nobody has recorded one.
    const raw = customers.find(
        (c: { id: string }) => c.id === selectedCustomerId,
    )?.default_core_fulfilment_mode;
    const arrangement: "EXCHANGE" | "REPAIR_RETURN" | null =
        raw === "EXCHANGE" || raw === "REPAIR_RETURN" ? raw : null;

    // Follow the customer's arrangement until someone overrides it by hand. Once they
    // have, stop moving it under them — a clerk who deliberately chose repair-and-return
    // should not have it silently reset by re-picking the customer.
    useEffect(() => {
        if (touchedMode.current) return;
        form.setValue("fulfilment_mode", arrangement ?? "EXCHANGE");
    }, [arrangement, form]);

    const modeProvenance: "requested" | "customer" | "default" =
        touchedMode.current ? "requested" : arrangement ? "customer" : "default";

    const createMutation = useMutation({
        mutationFn: (data: FormData) => {
            const payload: any = {
                ...data,
                ...(data.core_number?.trim() ? { core_number: data.core_number.trim() } : { core_number: undefined }),
                core_credit_value: data.core_credit_value ? data.core_credit_value : null,
                customer: data.customer && data.customer !== "__none__" ? data.customer : null,
                order: data.order && data.order !== ORDER_NONE ? data.order : null,
            };
            return api.api_Cores_create(payload);
        },
        onSuccess: (data) => {
            queryClient.invalidateQueries(matchKey(["cores"]));
            toast.success("Core received successfully");
            navigate({ to: `/reman/cores/${data.id}` });
        },
        onError: (error: any) => {
            toast.error(error?.message || "Failed to receive core");
            setIsSubmitting(false);
        },
    });

    const onSubmit = (data: FormData) => {
        setIsSubmitting(true);
        createMutation.mutate(data);
    };

    // A single-record form: the centred max-w-3xl card, as New work order.
    return (
        <div className="container mx-auto max-w-3xl space-y-6 p-6">
            <div className="flex items-center gap-4">
                {/* Pulled left by the icon button's own padding, so the arrow lines up
                    with the card's edge. */}
                <Button variant="ghost" size="icon" className="-ml-2.5" asChild>
                    <Link to="/reman/cores" aria-label="Back to cores">
                        <ArrowLeft className="h-4 w-4" />
                    </Link>
                </Button>
                <div>
                    <h1 className="text-2xl font-bold flex items-center gap-2">
                        <Package className="h-6 w-6" />
                        Receive Core
                    </h1>
                    <p className="text-muted-foreground">
                        Log an incoming core for remanufacturing
                    </p>
                </div>
            </div>

            <Card>
                <CardHeader>
                    <CardTitle>Core Information</CardTitle>
                    <CardDescription>
                        Enter the details of the incoming core
                    </CardDescription>
                </CardHeader>
                <CardContent>
                    <Form {...form}>
                        <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-6">
                            <div className="grid grid-cols-2 items-start gap-4">
                                <FormField
                                    control={form.control}
                                    name="core_number"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel>Core Number</FormLabel>
                                            <FormControl>
                                                <Input placeholder="Assigned on save" {...field} />
                                            </FormControl>
                                            <FormDescription>
                                                Leave blank to have one assigned, or enter your own tag
                                            </FormDescription>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />

                                <FormField
                                    control={form.control}
                                    name="serial_number"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel>Serial Number</FormLabel>
                                            <FormControl>
                                                <Input placeholder="OEM serial if available" {...field} />
                                            </FormControl>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />
                            </div>

                            <div className="grid grid-cols-2 items-start gap-4">
                                <FormField
                                    control={form.control}
                                    name="core_type"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel>Core Type *</FormLabel>
                                            <Select onValueChange={field.onChange} value={field.value}>
                                                <FormControl>
                                                    <SelectTrigger className="w-full">
                                                        <SelectValue placeholder="Select core type" />
                                                    </SelectTrigger>
                                                </FormControl>
                                                <SelectContent>
                                                    {partTypes.map((pt: any) => (
                                                        <SelectItem key={pt.id} value={pt.id}>
                                                            {pt.name}
                                                        </SelectItem>
                                                    ))}
                                                </SelectContent>
                                            </Select>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />

                                <FormField
                                    control={form.control}
                                    name="received_date"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel>Received Date *</FormLabel>
                                            <FormControl>
                                                <DatePicker value={field.value} onChange={field.onChange} />
                                            </FormControl>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />
                            </div>

                            <div className="grid grid-cols-2 items-start gap-4">
                                <FormField
                                    control={form.control}
                                    name="source_type"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel>Source Type *</FormLabel>
                                            <Select onValueChange={field.onChange} value={field.value}>
                                                <FormControl>
                                                    <SelectTrigger className="w-full">
                                                        <SelectValue />
                                                    </SelectTrigger>
                                                </FormControl>
                                                <SelectContent>
                                                    <SelectItem value="CUSTOMER_RETURN">Customer Return</SelectItem>
                                                    <SelectItem value="PURCHASED">Purchased Core</SelectItem>
                                                    <SelectItem value="WARRANTY">Warranty Return</SelectItem>
                                                    <SelectItem value="TRADE_IN">Trade-In</SelectItem>
                                                </SelectContent>
                                            </Select>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />

                                <FormField
                                    control={form.control}
                                    name="source_reference"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel>Reference Number</FormLabel>
                                            <FormControl>
                                                <Input placeholder="RMA, PO, or other reference" {...field} />
                                            </FormControl>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />
                            </div>

                            <div className="grid grid-cols-2 items-start gap-4">
                                <FormField
                                    control={form.control}
                                    name="customer"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel>{purchased ? "Bought from" : "Customer"}</FormLabel>
                                            <Select onValueChange={field.onChange} value={field.value}>
                                                <FormControl>
                                                    <SelectTrigger className="w-full">
                                                        <SelectValue placeholder={purchased ? "Select supplier (optional)" : "Select customer (optional)"} />
                                                    </SelectTrigger>
                                                </FormControl>
                                                <SelectContent>
                                                    <SelectItem value="__none__">{purchased ? "No supplier" : "No customer"}</SelectItem>
                                                    {customers.map((c: any) => (
                                                        <SelectItem key={c.id} value={c.id}>
                                                            {c.name}
                                                        </SelectItem>
                                                    ))}
                                                </SelectContent>
                                            </Select>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />

                                <FormField
                                    control={form.control}
                                    name="fulfilment_mode"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel>Fulfilment *</FormLabel>
                                            <Select
                                                onValueChange={(v) => {
                                                    // Mark as a deliberate override so the
                                                    // customer's arrangement stops driving it.
                                                    touchedMode.current = true;
                                                    field.onChange(v);
                                                }}
                                                value={field.value}
                                            >
                                                <FormControl>
                                                    <SelectTrigger className="w-full">
                                                        <SelectValue />
                                                    </SelectTrigger>
                                                </FormControl>
                                                <SelectContent>
                                                    {/* The CONSEQUENCE, not the enum. A clerk
                                                        shouldn't need to know what
                                                        REPAIR_RETURN implies about harvest
                                                        pooling to answer correctly. */}
                                                    <SelectItem value="EXCHANGE">
                                                        They get a unit from stock
                                                    </SelectItem>
                                                    <SelectItem value="REPAIR_RETURN">
                                                        This unit goes back to them
                                                    </SelectItem>
                                                </SelectContent>
                                            </Select>
                                            <FormDescription>
                                                {modeProvenance === "customer"
                                                    ? "From this customer's standing arrangement."
                                                    : modeProvenance === "requested"
                                                        ? "Overridden for this core."
                                                        : selectedCustomerId && selectedCustomerId !== "__none__"
                                                            ? "No arrangement on record for this customer — "
                                                              + "defaulting to stock. Set one on the company "
                                                              + "to stop guessing per core."
                                                            : "No customer picked — defaulting to a unit from stock."}
                                            </FormDescription>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />

                                <FormField
                                    control={form.control}
                                    name="order"
                                    render={({ field }) => (
                                        <FormItem className="col-span-2">
                                            <FormLabel>For order{mode === "REPAIR_RETURN" ? " *" : ""}</FormLabel>
                                            <CoreOrderSelect
                                                className="w-full"
                                                companyId={selectedCustomerId && selectedCustomerId !== "__none__" ? selectedCustomerId : null}
                                                value={field.value ?? ORDER_NONE}
                                                onChange={field.onChange}
                                                required={mode === "REPAIR_RETURN"}
                                            />
                                            <FormDescription>
                                                {mode === "REPAIR_RETURN"
                                                    ? "The customer order this unit is repaired against."
                                                    : "Optional: the order this exchange core came in against."}
                                            </FormDescription>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />
                            </div>

                            <div className="grid grid-cols-2 items-start gap-4">
                                <FormField
                                    control={form.control}
                                    name="condition_grade"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel>Condition Grade *</FormLabel>
                                            <Select onValueChange={field.onChange} value={field.value}>
                                                <FormControl>
                                                    <SelectTrigger className="w-full">
                                                        <SelectValue />
                                                    </SelectTrigger>
                                                </FormControl>
                                                <SelectContent>
                                                    <SelectItem value="A">Grade A - Excellent</SelectItem>
                                                    <SelectItem value="B">Grade B - Good</SelectItem>
                                                    <SelectItem value="C">Grade C - Fair</SelectItem>
                                                    <SelectItem value="SCRAP">Scrap - Not Usable</SelectItem>
                                                </SelectContent>
                                            </Select>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />

                                <FormField
                                    control={form.control}
                                    name="core_credit_value"
                                    render={({ field }) => (
                                        <FormItem>
                                            <FormLabel>Credit Value ($)</FormLabel>
                                            <FormControl>
                                                <Input
                                                    type="number"
                                                    step="0.01"
                                                    placeholder="0.00"
                                                    {...field}
                                                />
                                            </FormControl>
                                            <FormDescription>
                                                Core credit to be issued
                                            </FormDescription>
                                            <FormMessage />
                                        </FormItem>
                                    )}
                                />
                            </div>

                            <FormField
                                control={form.control}
                                name="condition_notes"
                                render={({ field }) => (
                                    <FormItem>
                                        <FormLabel>Condition Notes</FormLabel>
                                        <FormControl>
                                            <Textarea
                                                placeholder="Describe the condition of the core..."
                                                rows={3}
                                                {...field}
                                            />
                                        </FormControl>
                                        <FormMessage />
                                    </FormItem>
                                )}
                            />

                            <div className="flex justify-end gap-4">
                                <Button type="button" variant="outline" asChild>
                                    <Link to="/reman/cores">Cancel</Link>
                                </Button>
                                <Button type="submit" disabled={isSubmitting}>
                                    {isSubmitting && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                                    Receive Core
                                </Button>
                            </div>
                        </form>
                    </Form>
                </CardContent>
            </Card>
        </div>
    );
}

export default CoreReceiveFormPage;
