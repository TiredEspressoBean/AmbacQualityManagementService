// src/App.tsx
import {RouterProvider} from "@tanstack/react-router";
import {createAppRouter} from "@/router";
import {ThemeProvider} from "@/components/theme-provider";
import {TenantProvider} from "@/components/tenant-provider";
import {Toaster} from "@/components/ui/sonner";
import {QueryClientProvider} from "@tanstack/react-query";
import {useEffect, useRef} from "react";
import { queryClient } from '@/lib/queryClient'
import { ReactQueryDevtools } from '@tanstack/react-query-devtools';
import { TanStackRouterDevtools } from '@tanstack/react-router-devtools';
import { api } from "@/lib/api/generated";
import { clearLastAuthUser } from "@/hooks/useAuthUser";
import { toast } from "sonner";
import { ConfirmHost } from "@/components/ui/confirm-dialog";

// Create router with queryClient for data prefetching
const router = createAppRouter(queryClient);

/** Queries readable signed out, which a 401 must not remove: the organization (branding),
 *  the sign-in notice (system-use banner, whether email is on) and a reset or invitation
 *  link's check. */
const SIGNED_OUT_QUERIES = new Set(["tenant", "sign-in-notice", "password-reset-check", "invitation-check"]);

/** The React Query devtools (bottom right) and the router's (bottom left): on in dev,
 *  never in a build. localStorage "rq-devtools" = "0" hides both (walks, screenshots). */
function showQueryDevtools(): boolean {
    if (!import.meta.env.DEV) return false;
    try {
        return window.localStorage.getItem("rq-devtools") !== "0";
    } catch {
        return true;
    }
}

// A backstop, not a budget: a request stranded when the server restarted mid-flight
// never settled, and its page sat on the skeleton until a reload (cores, calendar —
// walk 2026-12-02). Timed out, the query errors and retries. Generous, so a big export
// or a report render isn't cut short. Set here, before the first query fires; the
// generated clients share this one instance.
api.axios.defaults.timeout = 120_000;

export default function App() {
    const interceptorSetup = useRef(false);

    useEffect(() => {
        // Fetch CSRF token on app load using the api client's axios instance
        api.axios.get("/api/csrf/", {
            withCredentials: true,
        });

        // Set up 403 response interceptor (only once)
        if (!interceptorSetup.current) {
            interceptorSetup.current = true;

            api.axios.interceptors.response.use(
                (response) => response,
                (error) => {
                    const status = error.response?.status;
                    const errorDetail = error.response?.data?.detail || "";

                    // Handle 401 Unauthorized - session expired or not logged in
                    if (status === 401) {
                        clearLastAuthUser();
                        // Drop any cached user data — but keep what's readable signed out
                        // (SIGNED_OUT_QUERIES). Removing one drops it from under its
                        // observer: the organization query left TenantProvider on a
                        // detached "no organization" (sidebar read "uqmes"); the sign-in
                        // notice left the login page without the system-use notice and the
                        // forgot-password page offering email with email off.
                        queryClient.removeQueries({
                            predicate: (q) => !SIGNED_OUT_QUERIES.has(String(q.queryKey[0])),
                        });

                        // Only redirect if not already on login/signup pages
                        const publicPaths = ['/login', '/signup', '/password-reset-request', '/reset-password'];
                        const isPublicPath = publicPaths.some(p => window.location.pathname.startsWith(p));

                        if (!isPublicPath) {
                            toast.error("Session Expired", {
                                description: "Please log in again.",
                            });
                            router.navigate({ to: '/login' });
                        }
                    }

                    // 403: only the tenant-access case is handled here (a toast and the
                    // /forbidden redirect). Every other refusal is the query or mutation
                    // layer's to report (lib/queryClient): this interceptor can't see a
                    // query's meta, so its "Permission Denied" landed on pages that show
                    // their own no-access state and doubled "Failed to load data" on the rest.
                    if (status === 403 && error.response?.data?.code === 'tenant_access_denied') {
                        toast.error("Tenant Access Denied", {
                            id: "tenant-access-denied",
                            description: errorDetail || "You don't have access to this tenant.",
                        });
                        if (window.location.pathname !== '/forbidden') {
                            router.navigate({ to: '/forbidden' });
                        }
                    }

                    // Re-throw the error so individual handlers can still catch it
                    return Promise.reject(error);
                }
            );
        }
    }, []);

    return (
        <QueryClientProvider client={queryClient}>
            {/* Dev only. Its floating button can sit over a page's last row in a walk's
                screenshots: hide it with localStorage["rq-devtools"] = "0". */}
            {showQueryDevtools() && <ReactQueryDevtools initialIsOpen={false} />}
            <ThemeProvider>
                <TenantProvider>
                    <RouterProvider router={router}/>
                    {/* Route matches, their status and loader state: what a page stuck on
                        the route skeleton is waiting for. Bottom left, clear of the Query one. */}
                    {showQueryDevtools() && <TanStackRouterDevtools router={router} position="bottom-left" />}
                    <Toaster/>
                    <ConfirmHost/>
                </TenantProvider>
            </ThemeProvider>
        </QueryClientProvider>);
}
