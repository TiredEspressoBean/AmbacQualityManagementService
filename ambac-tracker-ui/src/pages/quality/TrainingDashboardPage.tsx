import { Link } from "@tanstack/react-router"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { GraduationCap, AlertTriangle, CheckCircle2, Clock, Loader2, Users } from "lucide-react"
import { useTrainingStats, trainingStatsOptions } from "@/hooks/useTrainingStats"
import { useExpiringTraining, expiringTrainingOptions } from "@/hooks/useExpiringTraining"
import { useMyTraining, myTrainingOptions } from "@/hooks/useMyTraining"
import { StatusBadge } from "@/components/ui/status-badge"
import { Badge } from "@/components/ui/badge"
import type { QueryClient } from "@tanstack/react-query"
import { formatDate } from "@/lib/date-only";
import { usePermissionSet } from "@/hooks/useMyPermissions";

// Prefetch function for route loader
export const prefetchTrainingDashboard = (queryClient: QueryClient) => {
    queryClient.prefetchQuery(trainingStatsOptions());
    queryClient.prefetchQuery(expiringTrainingOptions());
    queryClient.prefetchQuery(myTrainingOptions());
};

export function TrainingDashboardPage() {
    const perms = usePermissionSet()
    const canReviewOverrides = perms.has("view_auditlog")
    // Everyone sees their own training due; the whole register is for whoever records
    // training (QA, leads, managers) — colleagues' gaps are HR-sensitive (walk 2026-11-30).
    const seesEveryonesDue = perms.has("change_trainingrecord")
    const canManageTypes = perms.has("add_trainingtype") || perms.has("change_trainingtype")
    const canRecord = perms.has("add_trainingrecord")
    const canManageReminders = perms.has("change_notificationschedule")
    const { data: stats, isLoading: statsLoading } = useTrainingStats()
    const { data: expiringData, isLoading: expiringLoading } = useExpiringTraining()
    const { data: myTrainingData, isLoading: myTrainingLoading } = useMyTraining()

    const expiringSoon = expiringData?.results ?? expiringData ?? []
    const myTraining = myTrainingData?.results ?? myTrainingData ?? []
    // Totals from the response's count: the lists are a page, so their length stopped
    // at 25 and "+N more" under-said it (audit 2026-12-03).
    const totalOf = (d: unknown, list: unknown) =>
        (d as { count?: number } | undefined)?.count ?? (Array.isArray(list) ? list.length : 0)
    const expiringTotal = totalOf(expiringData, expiringSoon)
    const myTrainingTotal = totalOf(myTrainingData, myTraining)

    return (
        <div className="container mx-auto p-6">
            <h1 className="text-2xl font-bold mb-6">Training Dashboard</h1>

            <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-4 mb-6">
                <Card>
                    <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                        <CardTitle className="text-sm font-medium">Total Records</CardTitle>
                        <GraduationCap className="h-4 w-4 text-muted-foreground" />
                    </CardHeader>
                    <CardContent>
                        <div className="text-2xl font-bold">
                            {statsLoading ? <Loader2 className="h-6 w-6 animate-spin" /> : (stats?.total_records ?? 0)}
                        </div>
                        <p className="text-xs text-muted-foreground">Training completions</p>
                    </CardContent>
                </Card>

                <Card>
                    <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                        <CardTitle className="text-sm font-medium">Current</CardTitle>
                        <CheckCircle2 className="h-4 w-4 text-success" />
                    </CardHeader>
                    <CardContent>
                        <div className="text-2xl font-bold text-success">
                            {statsLoading ? <Loader2 className="h-6 w-6 animate-spin" /> : (stats?.current ?? 0)}
                        </div>
                        <p className="text-xs text-muted-foreground">Valid training</p>
                    </CardContent>
                </Card>

                <Card>
                    <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                        <CardTitle className="text-sm font-medium">Records expiring</CardTitle>
                        <Clock className="h-4 w-4 text-warning" />
                    </CardHeader>
                    <CardContent>
                        <div className="text-2xl font-bold text-warning">
                            {statsLoading ? <Loader2 className="h-6 w-6 animate-spin" /> : (stats?.expiring_soon ?? 0)}
                        </div>
                        {/* Every record, required or not — Training Due counts only required
                            training, so the two numbers can differ. */}
                        <p className="text-xs text-muted-foreground">Any training record, within 30 days</p>
                    </CardContent>
                </Card>

                <Card>
                    <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                        <CardTitle className="text-sm font-medium">Expired</CardTitle>
                        <AlertTriangle className="h-4 w-4 text-destructive" />
                    </CardHeader>
                    <CardContent>
                        <div className="text-2xl font-bold text-destructive">
                            {statsLoading ? <Loader2 className="h-6 w-6 animate-spin" /> : (stats?.expired ?? 0)}
                        </div>
                        {/* Who: the count alone didn't say (renewed records aren't counted). */}
                        <Link to="/quality/training/records" search={{ status: 'expired' }}
                              className="text-xs text-muted-foreground underline underline-offset-2">
                            Needs renewal — see who
                        </Link>
                    </CardContent>
                </Card>
            </div>

            {/* The lists first, the quick links after them (walk 2026-12-02). */}
            <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-3">
                <Card className="order-last">
                    <CardHeader>
                        <CardTitle>Quick actions</CardTitle>
                        <CardDescription>Training management tasks</CardDescription>
                    </CardHeader>
                    <CardContent className="space-y-2">
                        <Link
                            to="/quality/training/matrix"
                            className="block p-3 rounded-lg border hover:bg-accent transition-colors"
                        >
                            <div className="font-medium">Training Matrix</div>
                            <div className="text-sm text-muted-foreground">Competency levels &amp; coverage across operators</div>
                        </Link>
                        <Link
                            to="/quality/training/due"
                            className="block p-3 rounded-lg border hover:bg-accent transition-colors"
                        >
                            <div className="font-medium">{seesEveryonesDue ? "Training Due" : "Your Training Due"}</div>
                            <div className="text-sm text-muted-foreground">
                                {seesEveryonesDue
                                    ? "Who is missing, overdue or about to expire on required training"
                                    : "Required training you're missing, overdue on or about to expire"}
                            </div>
                        </Link>
                        {canManageReminders && (
                            <Link
                                to="/quality/training/reminders"
                                className="block p-3 rounded-lg border hover:bg-accent transition-colors"
                            >
                                <div className="font-medium">Reminders</div>
                                <div className="text-sm text-muted-foreground">Scheduled nudges about training that is due</div>
                            </Link>
                        )}
                        <Link
                            to="/quality/training/records"
                            className="block p-3 rounded-lg border hover:bg-accent transition-colors"
                        >
                            <div className="font-medium">View All Training Records</div>
                            <div className="text-sm text-muted-foreground">Browse and manage training completions</div>
                        </Link>
                        {canManageTypes && (
                            <Link
                                to="/quality/training/types"
                                className="block p-3 rounded-lg border hover:bg-accent transition-colors"
                            >
                                <div className="font-medium">Manage Training Types</div>
                                <div className="text-sm text-muted-foreground">Configure training categories</div>
                            </Link>
                        )}
                        <Link
                            to="/quality/training/roles"
                            className="block p-3 rounded-lg border hover:bg-accent transition-colors"
                        >
                            <div className="font-medium">Job Roles</div>
                            <div className="text-sm text-muted-foreground">Define roles &amp; required competencies</div>
                        </Link>
                        {canReviewOverrides && (
                            <Link
                                to="/quality/training/overrides"
                                className="block p-3 rounded-lg border hover:bg-accent transition-colors"
                            >
                                <div className="font-medium">Training Overrides</div>
                                <div className="text-sm text-muted-foreground">Steps worked without the training, on a supervisor&rsquo;s say-so</div>
                            </Link>
                        )}
                        {canRecord && (
                            <Link
                                to="/quality/training/records/new"
                                className="block p-3 rounded-lg border hover:bg-accent transition-colors"
                            >
                                <div className="font-medium">Record New Training</div>
                                <div className="text-sm text-muted-foreground">Add a training completion</div>
                            </Link>
                        )}
                    </CardContent>
                </Card>

                <Card>
                    <CardHeader>
                        <div className="flex items-center justify-between">
                            <div>
                                <CardTitle className="flex items-center gap-2">
                                    <Clock className="h-5 w-5" />
                                    Expiring Soon
                                </CardTitle>
                                <CardDescription>Training expiring within 30 days</CardDescription>
                            </div>
                            {expiringTotal > 0 && (
                                <Badge variant="secondary" className="bg-warning/15 text-foreground">
                                    {expiringTotal}
                                </Badge>
                            )}
                        </div>
                    </CardHeader>
                    <CardContent>
                        {expiringLoading ? (
                            <div className="flex items-center justify-center py-4">
                                <Loader2 className="h-6 w-6 animate-spin" />
                            </div>
                        ) : !Array.isArray(expiringSoon) || expiringSoon.length === 0 ? (
                            <p className="text-sm text-muted-foreground">No training expiring soon</p>
                        ) : (
                            <div className="space-y-2">
                                {expiringSoon.slice(0, 5).map((record: any) => (
                                    <div
                                        key={record.id}
                                        className="p-2 rounded-lg border"
                                    >
                                        <div className="flex items-center justify-between">
                                            <span className="min-w-0 truncate text-sm font-medium"
                                                  title={record.user_info?.full_name || record.user_info?.username}>
                                                {record.user_info?.full_name || record.user_info?.username}
                                            </span>
                                            <div className="flex items-center gap-1 shrink-0">
                                                <Badge variant="outline" className="text-[10px]">{record.level_display === "Completed" ? "Completed" : `L${record.level ?? 3}`}</Badge>
                                                <StatusBadge status="EXPIRING_SOON" size="sm" />
                                            </div>
                                        </div>
                                        <div className="text-xs text-muted-foreground mt-1">
                                            {record.training_type_info?.name}
                                            {record.expires_date && (
                                                <span className="ml-2">
                                                    Expires: {formatDate(record.expires_date)}
                                                </span>
                                            )}
                                        </div>
                                    </div>
                                ))}
                                {expiringTotal > 5 && (
                                    <Link
                                        to="/quality/training/records"
                                        search={{ status: 'expiring_soon' }}
                                        className="block text-xs text-muted-foreground text-center pt-2 hover:underline"
                                    >
                                        +{expiringTotal - 5} more expiring
                                    </Link>
                                )}
                            </div>
                        )}
                    </CardContent>
                </Card>

                <Card>
                    <CardHeader>
                        <CardTitle className="flex items-center gap-2">
                            <Users className="h-5 w-5" />
                            My Training
                        </CardTitle>
                        <CardDescription>Your training records</CardDescription>
                    </CardHeader>
                    <CardContent>
                        {myTrainingLoading ? (
                            <div className="flex items-center justify-center py-4">
                                <Loader2 className="h-6 w-6 animate-spin" />
                            </div>
                        ) : !Array.isArray(myTraining) || myTraining.length === 0 ? (
                            <p className="text-sm text-muted-foreground">No training records</p>
                        ) : (
                            <div className="space-y-2">
                                {myTraining.slice(0, 5).map((record: any) => (
                                    <div
                                        key={record.id}
                                        className="p-2 rounded-lg border"
                                    >
                                        <div className="flex items-center justify-between">
                                            <span className="min-w-0 truncate text-sm font-medium"
                                                  title={record.training_type_info?.name}>
                                                {record.training_type_info?.name}
                                            </span>
                                            <div className="flex items-center gap-1 shrink-0">
                                                <Badge variant="outline" className="text-[10px]">{record.level_display === "Completed" ? "Completed" : `L${record.level ?? 3}`}</Badge>
                                                <StatusBadge
                                                    status={record.status?.toUpperCase() || 'CURRENT'}
                                                    size="sm"
                                                />
                                            </div>
                                        </div>
                                        <div className="text-xs text-muted-foreground mt-1">
                                            Completed: {formatDate(record.completed_date)}
                                            {record.expires_date && (
                                                <span className="ml-2">
                                                    | Expires: {formatDate(record.expires_date)}
                                                </span>
                                            )}
                                        </div>
                                    </div>
                                ))}
                                {myTrainingTotal > 5 && (
                                    <p className="text-xs text-muted-foreground text-center pt-2">
                                        +{myTrainingTotal - 5} more records
                                    </p>
                                )}
                            </div>
                        )}
                    </CardContent>
                </Card>
            </div>
        </div>
    )
}
