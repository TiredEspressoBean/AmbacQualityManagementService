// src/hooks/useAuthUser.ts
import { useQuery, queryOptions } from '@tanstack/react-query'
import { api } from '@/lib/api/generated'
import { apiErrorStatus } from '@/lib/api-error'

// Tenant-group shape on the auth payload — exactly what the backend returns:
// `[{id: str(TenantGroup UUID), name}]` (TenantAwareUserDetailsSerializer.get_groups).
// No other fields exist; don't add phantoms here.
export type AuthUserGroup = {
    id: string | number;
    name: string;
};

// Extended auth user type with fields returned by backend but not in OpenAPI
// spec. The `auth/user/` endpoint's serializer doesn't declare these — they
// get injected at request time by `UserDetailsView.retrieve` (Tracker/viewsets
// /core.py) or come from dj-rest-auth's UserDetailsSerializer. Keep this
// extension in sync with what the backend actually returns. Long-term fix:
// write a tenant-aware UserDetailsSerializer so drf-spectacular emits these
// in the spec.
// NOTE: there is deliberately no `id` here. The endpoint returns the user as
// `pk` (see TenantAwareUserDetails). An optional `id?: number` used to sit in
// this block, which made `me.id` compile everywhere while always evaluating to
// undefined — the DWI signature nodes recorded `user_id: null` for every
// signature taken in the player because of it. Use `me.pk`.
export type AuthUser = Awaited<ReturnType<typeof api.auth_user_retrieve>> & {
    // full_name / date_joined / parent_company are on the payload now
    // (TenantAwareUserDetailsSerializer); they used to be optional phantoms here, so
    // the profile page fell back to the username, "—" and "No company assigned".
    // Tenant-scoped groups (UserRole memberships in the user's tenant), NOT
    // Django auth groups — TenantAwareUserDetailsSerializer.get_groups returns
    // TenantGroup rows filtered to the user's tenant. There is no separate
    // `tenant_groups` field on any user endpoint; this is the only one.
    groups?: AuthUserGroup[];
};

// The last signed-in user, kept in this browser so a server restart or a lost connection
// doesn't render the signed-out sidebar while /auth/user can't answer: the app shows who
// you were and the banner says the server can't be reached. Only a 401 (or logging out)
// forgets it — clearLastAuthUser(). A placeholder only: nothing is authorised by it.
const LAST_USER_KEY = 'uqmes:last-auth-user';

function readLastAuthUser(): AuthUser | undefined {
    try {
        const raw = window.localStorage.getItem(LAST_USER_KEY);
        return raw ? (JSON.parse(raw) as AuthUser) : undefined;
    } catch {
        return undefined;
    }
}

export function clearLastAuthUser() {
    try { window.localStorage.removeItem(LAST_USER_KEY); } catch { /* storage unavailable */ }
}

export const authUserOptions = () => queryOptions<AuthUser>({
    queryKey: ['authUser'] as const,
    queryFn: async () => {
        const user = await api.auth_user_retrieve() as AuthUser;
        try { window.localStorage.setItem(LAST_USER_KEY, JSON.stringify(user)); } catch { /* ignore */ }
        return user;
    },
});

export function useAuthUser() {
    return useQuery({
        ...authUserOptions(),
        staleTime: 5 * 60 * 1000, // treat as fresh for 5 minutes
        // Not signed in (401/403) is an answer: no retry. A server error or no connection
        // is "can't reach the server": keep retrying in the background (a runserver reload
        // takes up to ~35 s), showing the last known user meanwhile — never signed out
        // for a 5xx (walks 2026-12-02).
        retry: (_failureCount, error) => {
            const status = apiErrorStatus(error);
            return status === undefined || status >= 500;
        },
        retryDelay: (attempt) => Math.min(1000 * 2 ** attempt, 8000),
        placeholderData: readLastAuthUser,
    })
}
