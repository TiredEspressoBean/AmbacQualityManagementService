import { cn } from '@/lib/utils';
import { RefreshCw } from 'lucide-react';

interface VisitCountBadgeProps {
  current: number;
  max: number;
  className?: string;
}

/**
 * Badge showing rework visit count (e.g., "2/3").
 * Changes color as visits approach max.
 */
export function VisitCountBadge({ current, max, className }: VisitCountBadgeProps) {
  const ratio = current / max;

  const colorClass =
    ratio < 0.5
      ? 'bg-success/15 text-foreground'
      : ratio < 0.8
        ? 'bg-warning/20 text-foreground'
        : 'bg-destructive/15 text-foreground';

  return (
    <div
      className={cn(
        'flex items-center gap-1 px-1.5 py-0.5 rounded-full text-xs font-medium',
        colorClass,
        className
      )}
    >
      <RefreshCw className="h-3 w-3" />
      <span>
        {current}/{max}
      </span>
    </div>
  );
}
