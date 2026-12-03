import { cn } from '@/lib/utils';
import { badgeVariants } from '@/components/ui/badge';
import { ClipboardCheck, FlaskConical } from 'lucide-react';

interface QAIndicatorProps {
  /** Whether QA signoff is required */
  qaRequired?: boolean;
  /** Sampling rate percentage (0-100) */
  samplingRate?: number;
  className?: string;
}

/**
 * Indicator showing QA requirements for a step.
 */
export function QAIndicator({ qaRequired, samplingRate, className }: QAIndicatorProps) {
  if (!qaRequired && !samplingRate) return null;

  return (
    <div className={cn('flex items-center gap-1', className)}>
      {qaRequired && (
        <div
          // Badge tone variants (theme tokens), as every status chip.
          className={cn(badgeVariants({ variant: "info" }), "gap-0.5 px-1.5")}
          title="QA Signoff Required"
        >
          <ClipboardCheck className="h-3 w-3" />
          <span>QA</span>
        </div>
      )}
      {samplingRate !== undefined && samplingRate > 0 && (
        <div
          className={cn(badgeVariants({ variant: "info" }), "gap-0.5 px-1.5")}
          title={`${samplingRate}% Sampling`}
        >
          <FlaskConical className="h-3 w-3" />
          <span>{samplingRate}%</span>
        </div>
      )}
    </div>
  );
}
