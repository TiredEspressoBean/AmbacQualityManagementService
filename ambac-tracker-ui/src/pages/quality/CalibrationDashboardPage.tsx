import { Link } from "@tanstack/react-router"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Gauge, AlertTriangle, CheckCircle2, Clock, Loader2, Percent } from "lucide-react"
import { useCalibrationStats, calibrationStatsOptions } from "@/hooks/useCalibrationStats"
import { useCalibrationsDueSoon, calibrationsDueSoonOptions } from "@/hooks/useCalibrationsDueSoon"
import { useCalibrationsOverdue, calibrationsOverdueOptions } from "@/hooks/useCalibrationsOverdue"
import { useCalibrationRecords } from "@/hooks/useCalibrationRecords"
import { StatusBadge } from "@/components/ui/status-badge"
import { Badge } from "@/components/ui/badge"
import { ReportButton } from "@/components/reports/ReportButton"
import type { QueryClient } from "@tanstack/react-query"
import { formatDate } from "@/lib/date-only";

// Prefetch function for route loader
export const prefetchCalibrationDashboard = (queryClient: QueryClient) => {
    queryClient.prefetchQuery(calibrationStatsOptions());
    queryClient.prefetchQuery(calibrationsDueSoonOptions());
    queryClient.prefetchQuery(calibrationsOverdueOptions());
};

export function CalibrationDashboardPage() {
    const { data: stats, isLoading: statsLoading } = useCalibrationStats()
    const { data: dueSoonData, isLoading: dueSoonLoading } = useCalibrationsDueSoon()
    const { data: overdueData, isLoading: overdueLoading } = useCalibrationsOverdue()

    // Gauges whose latest calibration failed: FAIL records less the superseded ones.
    const { data: failedData, isLoading: failedLoading } = useCalibrationRecords({ result: "FAIL", limit: 100 })

    const dueSoon = dueSoonData?.results ?? dueSoonData ?? []
    const overdue = overdueData?.results ?? overdueData ?? []
    // Totals from the response's count: the lists are a page, so their length stopped
    // at 25 (audit 2026-12-03). `failed` is filtered here after fetching, so it keeps length.
    const totalOf = (d: unknown, list: unknown) =>
        (d as { count?: number } | undefined)?.count ?? (Array.isArray(list) ? list.length : 0)
    const dueSoonTotal = totalOf(dueSoonData, dueSoon)
    const overdueTotal = totalOf(overdueData, overdue)
    const failed = (failedData?.results ?? []).filter((r) => r.status !== "SUPERSEDED")

    return (
        <div className="container mx-auto p-6">
            <div className="flex items-center justify-between mb-6">
                <h1 className="text-2xl font-bold">Calibration Dashboard</h1>
                <div className="flex items-center gap-2">
                    <ReportButton
                        reportType="calibration_due"
                        label="Calibration Due"
                        params={{}}
                    />
                    <ReportButton
                        reportType="checking_aids"
                        label="Checking Aids"
                        params={{}}
                    />
                </div>
            </div>

            <div className="grid gap-4 md:grid-cols-3 lg:grid-cols-6 mb-6">
                <Card>
                    <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                        <CardTitle className="text-sm font-medium">Equipment</CardTitle>
                        <Gauge className="h-4 w-4 text-muted-foreground" />
                    </CardHeader>
                    <CardContent>
                        <div className="text-2xl font-bold">
                            {statsLoading ? <Loader2 className="h-6 w-6 animate-spin" /> : (stats?.total_equipment ?? 0)}
                        </div>
                        <p className="text-xs text-muted-foreground">With calibration records</p>
                    </CardContent>
                </Card>

                <Card>
                    <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                        {/* "Current — In calibration" read as being calibrated now. */}
                        <CardTitle className="text-sm font-medium">Calibrated</CardTitle>
                        <CheckCircle2 className="h-4 w-4 text-success" />
                    </CardHeader>
                    <CardContent>
                        <div className="text-2xl font-bold text-success">
                            {statsLoading ? <Loader2 className="h-6 w-6 animate-spin" /> : (stats?.current_calibrations ?? 0)}
                        </div>
                        <p className="text-xs text-muted-foreground">Calibration current</p>
                    </CardContent>
                </Card>

                <Card>
                    <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                        <CardTitle className="text-sm font-medium">Due Soon</CardTitle>
                        <Clock className="h-4 w-4 text-warning" />
                    </CardHeader>
                    <CardContent>
                        <div className="text-2xl font-bold text-warning">
                            {statsLoading ? <Loader2 className="h-6 w-6 animate-spin" /> : (stats?.due_soon ?? 0)}
                        </div>
                        <p className="text-xs text-muted-foreground">Within 30 days</p>
                    </CardContent>
                </Card>

                <Card>
                    <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                        <CardTitle className="text-sm font-medium">Overdue</CardTitle>
                        <AlertTriangle className="h-4 w-4 text-destructive" />
                    </CardHeader>
                    <CardContent>
                        <div className="text-2xl font-bold text-destructive">
                            {statsLoading ? <Loader2 className="h-6 w-6 animate-spin" /> : (stats?.overdue ?? 0)}
                        </div>
                        <p className="text-xs text-muted-foreground">Past due</p>
                    </CardContent>
                </Card>

                <Card>
                    <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                        <CardTitle className="text-sm font-medium">Failed</CardTitle>
                        <AlertTriangle className="h-4 w-4 text-destructive" />
                    </CardHeader>
                    <CardContent>
                        <div className="text-2xl font-bold text-destructive">
                            {statsLoading ? <Loader2 className="h-6 w-6 animate-spin" /> : (stats?.failed ?? 0)}
                        </div>
                        <p className="text-xs text-muted-foreground">Latest calibration failed: out of use</p>
                    </CardContent>
                </Card>

                <Card>
                    <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
                        <CardTitle className="text-sm font-medium">Compliance</CardTitle>
                        <Percent className="h-4 w-4 text-muted-foreground" />
                    </CardHeader>
                    <CardContent>
                        <div className="text-2xl font-bold">
                            {statsLoading ? <Loader2 className="h-6 w-6 animate-spin" /> : `${stats?.compliance_rate ?? 0}%`}
                        </div>
                        <p className="text-xs text-muted-foreground">In compliance</p>
                    </CardContent>
                </Card>
            </div>

            {/* Most urgent first: failed gauges (out of use), then overdue, then due soon;
                the quick links after the content (walk 2026-12-02). */}
            <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-4">
                <Card>
                    <CardHeader>
                        <div className="flex items-center justify-between">
                            <div>
                                <CardTitle className="flex items-center gap-2">
                                    <AlertTriangle className="h-5 w-5 text-destructive" />
                                    Failed
                                </CardTitle>
                                <CardDescription>Latest calibration failed: out of use</CardDescription>
                            </div>
                            {failed.length > 0 && <Badge variant="destructive">{failed.length}</Badge>}
                        </div>
                    </CardHeader>
                    <CardContent>
                        {failedLoading ? (
                            <div className="flex items-center justify-center py-4">
                                <Loader2 className="h-6 w-6 animate-spin" />
                            </div>
                        ) : failed.length === 0 ? (
                            <p className="text-sm text-muted-foreground">No failed gauges</p>
                        ) : (
                            <div className="space-y-2">
                                {failed.slice(0, 5).map((record) => (
                                    <Link
                                        key={record.id}
                                        to="/quality/calibrations/records/new"
                                        search={{ equipment: record.equipment }}
                                        title="Record its calibration"
                                        className="block rounded-lg border border-destructive/50 p-2 transition-colors hover:bg-accent"
                                    >
                                        <div className="flex items-center justify-between gap-2">
                                            <span className="line-clamp-2 min-w-0 text-sm font-medium">
                                                {(record.equipment_info as { name?: string } | null)?.name}
                                            </span>
                                            <StatusBadge status="FAIL" size="sm" />
                                        </div>
                                        <div className="mt-1 text-xs text-muted-foreground">
                                            Failed {formatDate(record.calibration_date)}
                                        </div>
                                    </Link>
                                ))}
                                {failed.length > 5 && (
                                    <Link
                                        to="/quality/calibrations/records"
                                        className="block pt-2 text-center text-xs text-destructive hover:underline"
                                    >
                                        +{failed.length - 5} more failed
                                    </Link>
                                )}
                            </div>
                        )}
                    </CardContent>
                </Card>

                <Card>
                    <CardHeader>
                        <div className="flex items-center justify-between">
                            <div>
                                <CardTitle className="flex items-center gap-2">
                                    <AlertTriangle className="h-5 w-5 text-destructive" />
                                    Overdue
                                </CardTitle>
                                <CardDescription>Equipment needing immediate attention</CardDescription>
                            </div>
                            {overdueTotal > 0 && (
                                <Badge variant="destructive">
                                    {overdueTotal}
                                </Badge>
                            )}
                        </div>
                    </CardHeader>
                    <CardContent>
                        {overdueLoading ? (
                            <div className="flex items-center justify-center py-4">
                                <Loader2 className="h-6 w-6 animate-spin" />
                            </div>
                        ) : !Array.isArray(overdue) || overdue.length === 0 ? (
                            <p className="text-sm text-muted-foreground">No overdue calibrations</p>
                        ) : (
                            <div className="space-y-2">
                                {overdue.slice(0, 5).map((record: any) => (
                                    <Link
                                        key={record.id}
                                        to="/quality/calibrations/records/new"
                                        search={{ equipment: record.equipment }}
                                        title="Record its calibration"
                                        className="block p-2 rounded-lg border border-destructive/50 transition-colors hover:bg-accent"
                                    >
                                        <div className="flex items-center justify-between">
                                            <span className="line-clamp-2 min-w-0 text-sm font-medium">
                                                {record.equipment_info?.name}
                                            </span>
                                            <StatusBadge status="OVERDUE" size="sm" />
                                        </div>
                                        <div className="text-xs text-destructive mt-1">
                                            {record.equipment_info?.equipment_type}
                                            {record.days_overdue && (
                                                <span className="ml-2 font-medium">
                                                    {record.days_overdue} days overdue
                                                </span>
                                            )}
                                        </div>
                                    </Link>
                                ))}
                                {overdueTotal > 5 && (
                                    <Link
                                        to="/quality/calibrations/records"
                                        search={{ status: 'overdue' }}
                                        className="block text-xs text-destructive text-center pt-2 hover:underline"
                                    >
                                        +{overdueTotal - 5} more overdue
                                    </Link>
                                )}
                            </div>
                        )}
                    </CardContent>
                </Card>

                <Card>
                    <CardHeader>
                        <div className="flex items-center justify-between">
                            <div>
                                <CardTitle className="flex items-center gap-2">
                                    <Clock className="h-5 w-5" />
                                    Due Soon
                                </CardTitle>
                                <CardDescription>Calibrations due within 30 days</CardDescription>
                            </div>
                            {dueSoonTotal > 0 && (
                                <Badge variant="secondary" className="bg-warning/15 text-foreground">
                                    {dueSoonTotal}
                                </Badge>
                            )}
                        </div>
                    </CardHeader>
                    <CardContent>
                        {dueSoonLoading ? (
                            <div className="flex items-center justify-center py-4">
                                <Loader2 className="h-6 w-6 animate-spin" />
                            </div>
                        ) : !Array.isArray(dueSoon) || dueSoon.length === 0 ? (
                            <p className="text-sm text-muted-foreground">No calibrations due soon</p>
                        ) : (
                            <div className="space-y-2">
                                {dueSoon.slice(0, 5).map((record: any) => (
                                    <Link
                                        key={record.id}
                                        to="/quality/calibrations/records/new"
                                        search={{ equipment: record.equipment }}
                                        title="Record its calibration"
                                        className="block p-2 rounded-lg border transition-colors hover:bg-accent"
                                    >
                                        <div className="flex items-center justify-between">
                                            <span className="line-clamp-2 min-w-0 text-sm font-medium">
                                                {record.equipment_info?.name}
                                            </span>
                                            <StatusBadge status="DUE_SOON" size="sm" />
                                        </div>
                                        <div className="text-xs text-muted-foreground mt-1">
                                            {record.equipment_info?.equipment_type}
                                            {record.due_date && (
                                                <span className="ml-2">
                                                    Due: {formatDate(record.due_date)}
                                                </span>
                                            )}
                                        </div>
                                    </Link>
                                ))}
                                {dueSoonTotal > 5 && (
                                    <Link
                                        to="/quality/calibrations/records"
                                        search={{ status: 'due_soon' }}
                                        className="block text-xs text-muted-foreground text-center pt-2 hover:underline"
                                    >
                                        +{dueSoonTotal - 5} more due soon
                                    </Link>
                                )}
                            </div>
                        )}
                    </CardContent>
                </Card>

                <Card>
                    <CardHeader>
                        <CardTitle>Quick actions</CardTitle>
                        <CardDescription>Calibration management tasks</CardDescription>
                    </CardHeader>
                    <CardContent className="space-y-2">
                        <Link
                            to="/quality/calibrations/records"
                            className="block p-3 rounded-lg border hover:bg-accent transition-colors"
                        >
                            <div className="font-medium">View all calibration records</div>
                            <div className="text-sm text-muted-foreground">Browse calibration history</div>
                        </Link>
                        <Link
                            to="/quality/calibrations/records/new"
                            className="block p-3 rounded-lg border hover:bg-accent transition-colors"
                        >
                            <div className="font-medium">Record a calibration</div>
                            <div className="text-sm text-muted-foreground">Add a calibration event</div>
                        </Link>
                        <Link
                            to="/editor/equipment"
                            className="block p-3 rounded-lg border hover:bg-accent transition-colors"
                        >
                            <div className="font-medium">Manage equipment</div>
                            <div className="text-sm text-muted-foreground">View and edit equipment</div>
                        </Link>
                    </CardContent>
                </Card>
            </div>
        </div>
    )
}
