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

                    // Handle 403 Forbidden - permission denied
                    if (status === 403) {
                        // Skip 403 handling if not logged in (on public pages)
                        const publicPaths403 = ['/login', '/signup', '/password-reset-request', '/reset-password', '/'];
                        const isPublicPath403 = publicPaths403.some(p =>
                            p === '/' ? window.location.pathname === '/' : window.location.pathname.startsWith(p)
                        );
                        const isLoggedIn = queryClient.getQueryData(['authUser']) != null;

                        // Check if it's a tenant access error - this is critical, redirect
                        if (error.response?.data?.code === 'tenant_access_denied') {
                            toast.error("Tenant Access Denied", {
                                description: errorDetail || "You don't have access to this tenant.",
                            });
                            // Only redirect for critical tenant access issues
                            if (window.location.pathname !== '/forbidden') {
                                router.navigate({ to: '/forbidden' });
                            }
                        } else if (errorDetail && isLoggedIn && !isPublicPath403
                            && (error.config?.method ?? "get").toLowerCase() === "get"
                            && !error.config?.suppressErrorToast) {
                            // For other 403s with a message, show toast but don't redirect
                            // Only show if logged in and not on public pages. A refused WRITE
                            // is the mutation layer's to report (queryClient's handler, or the
                            // caller's own UI) — toasting it here too made two or three
                            // toasts per refusal (walks 2026-11-16/17). Reads only here.
                            toast.error("Permission Denied", {
                                description: errorDetail,
                            });
                        }
                        // For 403s without detail (background fetches), fail silently
                        // Let components handle missing data gracefully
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
