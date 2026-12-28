import { useMutation, useQuery } from "@tanstack/react-query";
import { Loader2 } from "lucide-react";
import { useParams } from "@tanstack/react-router";

import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { api } from "@/lib/api/generated";
import { apiErrorBody } from "@/lib/api/describeApiError";

/** A customer contact stops an organisation's emails with the link in one of them.
 *  Public: no sign-in, the link's token is the credential. Opening the page changes
 *  nothing (mail scanners open links); the button does. */
export default function UnsubscribePage() {
    const { token = "" } = useParams({ strict: false }) as { token?: string };
    const lookup = useQuery({
        queryKey: ["unsubscribe", token],
        queryFn: () => api.api_notifications_unsubscribe_retrieve({ params: { token } }),
        retry: false,
        meta: { suppressGlobalError: true },
    });
    const stop = useMutation({
        mutationFn: () => api.api_notifications_unsubscribe_create(undefined, { params: { token } }),
        meta: { suppressGlobalError: true },
    });

    const gone = (lookup.isError ? apiErrorBody(lookup.error)?.detail : null)
        ?? "This link has been used or is no longer valid.";

    return (
        <div className="flex min-h-screen items-center justify-center bg-background p-6">
            <Card className="w-full max-w-md">
                <CardHeader>
                    <CardTitle>Email preferences</CardTitle>
                    {lookup.data && !stop.isSuccess && (
                        <CardDescription>
                            Stop emails from {lookup.data.organization} to {lookup.data.email}?
                        </CardDescription>
                    )}
                </CardHeader>
                <CardContent className="space-y-4">
                    {lookup.isLoading && <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />}
                    {lookup.isError && (
                        <Alert>
                            <AlertDescription>{String(gone)}</AlertDescription>
                        </Alert>
                    )}
                    {lookup.data && stop.isSuccess && (
                        <p>Done. {stop.data.organization} won't email you any more.</p>
                    )}
                    {lookup.data && !stop.isSuccess && (
                        <>
                            {stop.isError && (
                                <Alert variant="destructive">
                                    <AlertDescription>
                                        {String(apiErrorBody(stop.error)?.detail ?? "That didn't work — try the link again.")}
                                    </AlertDescription>
                                </Alert>
                            )}
                            <Button onClick={() => stop.mutate()} disabled={stop.isPending}>
                                {stop.isPending && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                                Stop these emails
                            </Button>
                        </>
                    )}
                </CardContent>
            </Card>
        </div>
    );
}
