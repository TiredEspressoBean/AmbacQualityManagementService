import { StatusBadge as AppStatusBadge } from '@/components/ui/status-badge';

interface StatusBadgeProps {
  status: string;
  className?: string;
  showIcon?: boolean;
}

/**
 * Status badge for flow nodes and the work order header: the app's one StatusBadge
 * (Badge tone variants on theme tokens). It kept its own palette map with dark:
 * variants, so the same status read two ways (walk 2026-12-03); the import path stays
 * for its callers.
 */
export function StatusBadge({ status, className, showIcon = true }: StatusBadgeProps) {
  return <AppStatusBadge status={status} className={className} showIcon={showIcon} size="sm" />;
}
