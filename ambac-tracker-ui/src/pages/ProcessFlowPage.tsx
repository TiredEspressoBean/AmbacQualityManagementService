import { Combobox } from "@/components/ui/combobox";
import { QualityResultBadge } from "@/components/quality/QualityResultBadge";
import { useState, useCallback, useMemo, useEffect, useRef } from 'react';
import { ReactFlowProvider, type Node, type Edge } from '@xyflow/react';
import { validateProcessFlow, type ValidationResult } from '@/lib/process-validation';
import { ValidationPanel } from '@/components/flow/validation-panel';
import '@xyflow/react/dist/style.css';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { getCookie } from '@/lib/utils';
import { useQueryClient } from '@tanstack/react-query';
import { api } from '@/lib/api/generated';
import { matchKey } from '@/lib/query-filters';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Label } from '@/components/ui/label';
import { Input } from '@/components/ui/input';
import { Skeleton } from '@/components/ui/skeleton';
import { Separator } from '@/components/ui/separator';
import { Switch } from '@/components/ui/switch';
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { FlowCanvas, StepEditorPanel } from '@/components/flow';
import type { StepData as StepWithOrder } from '@/components/flow/use-steps-to-flow';
import { buildNodesAndEdges } from '@/components/flow/use-steps-to-flow';
import { FLOOR_GATES } from '@/components/flow/StepGatesField';
type StepData = StepWithOrder;
import { useRetrieveProcesses } from '@/hooks/useRetrieveProcesses';
import { useRetrieveProcessWithSteps } from '@/hooks/useRetrieveProcessWithSteps';
import { useUpdateProcess } from '@/hooks/useUpdateProcessWithSteps';
import { useRetrievePartTypes } from '@/hooks/useRetrievePartTypes';
import { useApproveProcess } from '@/hooks/useApproveProcess';
import { useSubmitProcessForApproval } from '@/hooks/useSubmitProcessForApproval';
import { useTenantContext } from '@/components/tenant-provider';
import { useDeprecateProcess } from '@/hooks/useDeprecateProcess';
import { useDuplicateProcess } from '@/hooks/useDuplicateProcess';
import { useProposeProcessChange } from '@/hooks/useProposeProcessChange';
import { usePcrForDraftProcess } from '@/hooks/usePcrForDraftProcess';
import { SubmitPcrDialog } from '@/components/change-control/SubmitPcrDialog';
import { ProposeChangeDialog, type ProposeChangeValues } from '@/components/change-control/ProposeChangeDialog';
import { formatDate } from '@/lib/date-only';
import { usePermissionSet } from '@/hooks/useMyPermissions';
import { useSearch, useNavigate } from '@tanstack/react-router';
import { toast } from 'sonner';
import { apiErrorMessage } from '@/lib/api/describeApiError';
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription,
  AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from '@/components/ui/alert-dialog';
import {
  DEMO_REMANUFACTURING_PROCESS,
  DEMO_STEP_EDGES,
  DEMO_WORKORDER_PART_COUNTS,
  DEMO_WORKORDER_INFO,
  DEMO_PART_JOURNEY,
  DEMO_PART_INFO,
  DEMO_STEP_METRICS,
  calculateBottleneckSeverity,
  DEMO_MODES,
  type DemoMode,
} from '@/lib/demo-data/process-flow-demo';
import { Save, RotateCcw, Plus, FileText, Package, Route, BarChart3, ClipboardCheck, X, Circle, Play, GitBranch, RefreshCw, Clock, CheckCircle, MoreVertical, Copy, FileEdit, Archive, ShieldCheck, Settings, Wrench } from 'lucide-react';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
  DropdownMenuSeparator,
  DropdownMenuLabel,
} from '@/components/ui/dropdown-menu';

// Map demo modes to icons
const MODE_ICONS: Record<DemoMode, typeof FileText> = {
  template: FileText,
  workorder: Package,
  'part-journey': Route,
  evaluation: BarChart3,
  'qa-checkpoints': ClipboardCheck,
};

// Node type options for adding new steps
const NODE_TYPE_OPTIONS = [
  { type: 'TASK', label: 'Task Step', icon: Circle, description: 'Standard work step' },
  { type: 'START', label: 'Start Step', icon: Play, description: 'Process entry point' },
  { type: 'DECISION', label: 'Decision Point', icon: GitBranch, description: 'Branching based on condition' },
  { type: 'REWORK', label: 'Rework Step', icon: RefreshCw, description: 'Step with visit limit' },
  { type: 'TIMER', label: 'Timer/Wait Step', icon: Clock, description: 'Step with expected duration' },
  { type: 'TERMINAL', label: 'Terminal Step', icon: CheckCircle, description: 'Process end point' },
  { type: 'RECEIVING', label: 'Receiving Inspection', icon: ClipboardCheck, description: 'Incoming material inspection gate' },
  { type: 'REPAIR', label: 'Repair', icon: Wrench, description: 'Off a check — taken when its repair code is raised' },
] as const;

/**
 * Format milliseconds to human-readable duration.
 */
function formatDuration(ms: number): string {
  if (ms < 60000) return `${Math.round(ms / 1000)}s`;
  if (ms < 3600000) return `${Math.round(ms / 60000)}m`;
  return `${(ms / 3600000).toFixed(1)}h`;
}

export default function ProcessFlowPage() {
  // Read process ID from URL query param (e.g., /process-flow?id=5)
  const searchParams = useSearch({ strict: false }) as { id?: string; step?: string };
  const navigate = useNavigate();
  const initialProcessId = searchParams.id || 'demo';

  const [selectedProcessId, setSelectedProcessId] = useState<string>(initialProcessId);
  const [selectedNode, setSelectedNode] = useState<Node | null>(null);
  const [editMode, setEditMode] = useState(false);
  const [hasChanges, setHasChanges] = useState(false);
  const [demoMode, setDemoMode] = useState<DemoMode>('template');
  const [localSteps, setLocalSteps] = useState<StepData[] | null>(null);
  const [localEdges, setLocalEdges] = useState<Edge[] | null>(null);
  // Reject edges added via the step panel's "Route rejected items to…" picker.
  // Merged into the stepEdges source fed to the canvas so they survive resyncs
  // (step edits) without needing imperative canvas access. Cleared on save/reset.
  const [pendingRejectEdges, setPendingRejectEdges] = useState<{ from_step: string; to_step: string; edge_type: string }[]>([]);
  // Pre-approval of a repair at a check, edited on the check's panel, keyed
  // "from->to". Kept beside the edges (like the reject edges above) so a canvas resync
  // can't lose it, and applied to both the canvas source and the save payload.
  const [preApprovalEdits, setPreApprovalEdits] = useState<Record<string, boolean>>({});
  const [nextStepId, setNextStepId] = useState(-1); // Negative numeric counter; stringified when used as a Step id

  // Process-level properties (for editing)
  type ProcessProps = {
    name: string;
    part_type: string | null;
    is_remanufactured: boolean;
  };
  const [localProcessProps, setLocalProcessProps] = useState<ProcessProps | null>(null);

  const isDemo = selectedProcessId === 'demo';
  const processId = isDemo ? null : selectedProcessId;

  // Fetch all processes for the selector
  const { data: processesData, isLoading: processesLoading } = useRetrieveProcesses({});

  // Fetch selected process with steps
  const { data: processWithSteps, isLoading: stepsLoading } = useRetrieveProcessWithSteps(
    { params: { id: processId! } },
    { enabled: !!processId }
  );

  // Fetch part types for the selector
  const { data: partTypesData } = useRetrievePartTypes();
  const partTypes = partTypesData?.results || [];

  // Mutations for process actions
  const updateProcess = useUpdateProcess();
  const approveProcess = useApproveProcess();
  const submitProcess = useSubmitProcessForApproval();
  // Regulated change control: a routing is submitted to its approvers, never approved
  // by its author from here (the server refuses the direct approve too).
  const { changeControlMode } = useTenantContext();
  const isRegulated = changeControlMode === 'REGULATED';
  const [approveConfirmOpen, setApproveConfirmOpen] = useState(false);
  const deprecateProcess = useDeprecateProcess();
  const duplicateProcess = useDuplicateProcess();

  // Initialize local steps when entering edit mode or changing process
  const baseStepsFromSource = useMemo(() => {
    if (isDemo) {
      return DEMO_REMANUFACTURING_PROCESS;
    }
    // Map from new process_steps structure (ProcessStep with nested step)
    const processSteps = processWithSteps?.process_steps || [];
    // Sort by order
    const sortedProcessSteps = [...processSteps].sort((a, b) => (a.order || 0) - (b.order || 0));
    return sortedProcessSteps.map((ps) => {
      const step = ps.step;
      return {
        id: step.id as string,
        name: step.name as string,
        operation_number: (step.operation_number as string | undefined) ?? "",
        order: ps.order as number, // order is on ProcessStep, not Step
        step_type: step.step_type as StepData['step_type'],
        is_decision_point: step.is_decision_point as boolean | undefined,
        decision_type: step.decision_type as StepData['decision_type'],
        is_terminal: step.is_terminal as boolean | undefined,
        terminal_status: step.terminal_status as StepData['terminal_status'],
        is_entry_point: ps.is_entry_point as boolean | undefined,
        description: step.description as string | undefined,
        max_visits: step.max_visits as number | null,
        // The step's gates as saved. Left out, the editor showed none, and adding one
        // saved that one alone — removing every other gate.
        gates: step.gates as StepWithOrder['gates'],
        revisit_assignment: (step.revisit_assignment as string | undefined) ?? 'ANY',
        revisit_role: (step.revisit_role as string | null | undefined) ?? null,
        expected_duration: step.expected_duration as string | null,
        requires_qa_signoff: step.requires_qa_signoff as boolean | undefined,
        qa_signoff_assurance: step.qa_signoff_assurance as string | undefined,
        sampling_required: step.sampling_required as boolean | undefined,
        min_sampling_rate: step.min_sampling_rate as number | undefined,
        requires_batch_completion: step.requires_batch_completion as boolean | undefined,
        pass_threshold: step.pass_threshold as number | undefined,
        requires_first_piece_inspection: step.requires_first_piece_inspection as boolean | undefined,
        fpi_scope: step.fpi_scope as string | undefined,
        sequencing_mode: step.sequencing_mode as string | undefined,
        block_on_quarantine: step.block_on_quarantine as boolean | undefined,
        block_on_measurement_failure: step.block_on_measurement_failure as boolean | undefined,
        is_outside_process: step.is_outside_process as boolean | undefined,
        outside_supplier: step.outside_supplier as string | null,
        outside_supplier_name: step.outside_supplier_name as string | null,
        outside_special_process: step.outside_special_process as string | undefined,
        outside_process_lead_days: step.outside_process_lead_days as number | null,
        repair_code: step.repair_code as string | null,
        repair_code_code: step.repair_code_code as string | null,
        repair_code_name: step.repair_code_name as string | null,
        labor_model: (step.labor_model ?? null) as StepData['labor_model'],
        timing: (step.timing ?? undefined) as StepData['timing'],
      };
    });
  }, [isDemo, processWithSteps?.process_steps]);

  // Build steps with mode-specific overlay data
  const steps: StepData[] = useMemo(() => {
    // Use local steps if editing, otherwise use base steps from source
    const baseSteps = editMode && localSteps ? localSteps : baseStepsFromSource;

    // For non-demo mode, just return base steps (no overlays needed)
    if (!isDemo) {
      return baseSteps;
    }

    // Enrich demo steps with mode-specific overlay data
    return baseSteps.map((step) => {
      const overlayData: Record<string, unknown> = {};

      switch (demoMode) {
        case 'workorder':
          overlayData.partCount = DEMO_WORKORDER_PART_COUNTS[step.id] || 0;
          overlayData.highlighted = (overlayData.partCount as number) > 0;
          break;

        case 'part-journey': {
          const journeySteps = DEMO_PART_JOURNEY.filter((j) => j.stepId === step.id);
          overlayData.visitedInJourney = journeySteps.length > 0;
          overlayData.journeyVisits = journeySteps;
          overlayData.highlighted = journeySteps.length > 0;
          break;
        }

        case 'evaluation': {
          const metrics = DEMO_STEP_METRICS[step.id];
          const severity = calculateBottleneckSeverity(step.id);
          overlayData.metrics = metrics;
          overlayData.bottleneckSeverity = severity;
          overlayData.isBottleneck = severity >= 0.6;
          overlayData.highlighted = severity >= 0.6;
          break;
        }

        case 'qa-checkpoints':
          overlayData.highlighted = step.requires_qa_signoff || step.sampling_required;
          break;
      }

      // eslint-disable-next-line local/no-double-cast-via-unknown -- _overlayData is a UI-only field added to the step; StepData is the display type accepted by FlowCanvas
      return {
        ...step,
        _overlayData: overlayData,
      } as unknown as StepData;
    });
  }, [isDemo, baseStepsFromSource, localSteps, editMode, demoMode]);

  // Step edges fed to the canvas. Reject edges added via the step panel's
  // "Route rejected items to…" picker are merged into this source so the canvas
  // renders them and they survive resyncs (the canvas rebuilds from this prop on
  // step edits). They flow back out through onEdgesChange → localEdges, so the
  // save payload picks them up. Cleared on save/reset.
  const baseStepEdges = useMemo(
    () =>
      (isDemo
        ? DEMO_STEP_EDGES
        // eslint-disable-next-line local/no-double-cast-via-unknown -- backend step_edges shape has wider edge_type union than FlowCanvas accepts; runtime values are always within the FlowCanvas-accepted subset
        : (processWithSteps?.step_edges as unknown as { from_step: string; to_step: string; edge_type: string; pre_approved?: boolean }[] | undefined)) ?? [],
    [isDemo, processWithSteps?.step_edges],
  );
  const mergedStepEdges = useMemo(() => {
    const all: { from_step: string; to_step: string; edge_type: string; pre_approved?: boolean }[] =
      pendingRejectEdges.length ? [...baseStepEdges, ...pendingRejectEdges] : baseStepEdges;
    if (Object.keys(preApprovalEdits).length === 0) return all;
    return all.map((e) => {
      const edited = preApprovalEdits[`${e.from_step}->${e.to_step}`];
      return edited === undefined ? e : { ...e, pre_approved: edited };
    });
  }, [baseStepEdges, pendingRejectEdges, preApprovalEdits]);

  // Initialize local steps and process props when entering edit mode
  const initializeLocalSteps = useCallback(() => {
    if (!localSteps) {
      setLocalSteps([...baseStepsFromSource]);
      // Set nextStepId to be higher than any existing numeric step id (demo ids are "1".."11").
      const numericIds = baseStepsFromSource
        .map(s => Number(s.id))
        .filter(n => Number.isFinite(n));
      const maxId = numericIds.length ? Math.max(...numericIds) : 0;
      setNextStepId(maxId + 1);
    }
    // Initialize process props if not already set
    if (!localProcessProps && processWithSteps) {
      setLocalProcessProps({
        name: processWithSteps.name || '',
        part_type: (processWithSteps.part_type as string | null) ?? null,
        is_remanufactured: processWithSteps.is_remanufactured || false,
      });
    }
  }, [baseStepsFromSource, localSteps, localProcessProps, processWithSteps]);

  // `?step=` opens that step in the side panel once the process has loaded — once,
  // so clicking elsewhere afterwards isn't undone.
  const focusStepId = searchParams.step;
  const focusedStepRef = useRef<string | null>(null);
  useEffect(() => {
    if (!focusStepId || focusedStepRef.current === focusStepId || steps.length === 0) return;
    const node = buildNodesAndEdges(steps).nodes.find((n) => n.id === focusStepId);
    if (node) {
      focusedStepRef.current = focusStepId;
      setSelectedNode(node);
    }
  }, [focusStepId, steps]);

  const onNodeClick = useCallback((_event: React.MouseEvent, node: Node) => {
    setSelectedNode(node);
  }, []);

  const onPaneClick = useCallback(() => {
    setSelectedNode(null);
  }, []);

  const handleAddStep = useCallback((stepType: string) => {
    initializeLocalSteps();

    const currentSteps = localSteps || baseStepsFromSource;
    const maxOrder = Math.max(...currentSteps.map(s => s.order), 0);

    const newStep: StepData = {
      id: String(nextStepId),
      name: `New ${stepType.charAt(0).toUpperCase() + stepType.slice(1).toLowerCase()} Step`,
      order: maxOrder + 1,
      step_type: stepType as StepData['step_type'],
      description: '',
      // A new step starts with the floor, as on the Edit Step form: without it, adding
      // one gate saved that one alone in place of the floor.
      gates: FLOOR_GATES.map((gate, order) => ({ gate, order })),
      // Set type-specific defaults
      ...(stepType === 'DECISION' && {
        is_decision_point: true,
        decision_type: 'MANUAL' as const,
      }),
      ...(stepType === 'TERMINAL' && {
        is_terminal: true,
        terminal_status: 'COMPLETED' as const,
      }),
      ...(stepType === 'REWORK' && {
        max_visits: 3,
      }),
      ...(stepType === 'TIMER' && {
        expected_duration: '1h',
      }),
    };

    setLocalSteps([...currentSteps, newStep]);
    setNextStepId(nextStepId - 1); // Decrement to get more negative IDs
    setHasChanges(true);

    // Auto-select the new node after a short delay to let React Flow render it
    setTimeout(() => {
      setSelectedNode({
        id: String(nextStepId),
        type: stepType,
        position: { x: 0, y: 0 },
        data: {
          label: newStep.name,
          step: newStep,
          isDecisionPoint: newStep.is_decision_point,
          decisionType: newStep.decision_type,
          isTerminal: newStep.is_terminal,
          terminalStatus: newStep.terminal_status,
          description: newStep.description,
          maxVisits: newStep.max_visits,
          expectedDuration: newStep.expected_duration,
        },
      });
    }, 100);
  }, [localSteps, baseStepsFromSource, nextStepId, initializeLocalSteps]);

  const handleNodeUpdate = useCallback((nodeId: string, data: Partial<StepData>) => {
    initializeLocalSteps();

    setLocalSteps(prev => {
      const steps = prev || baseStepsFromSource;
      return steps.map(step =>
        String(step.id) === nodeId
          ? { ...step, ...data }
          : step
      );
    });

    // Also update selectedNode so the editor panel shows current values
    setSelectedNode(prev => {
      if (!prev || prev.id !== nodeId) return prev;
      // ReactFlow types Node.data as an open record, so the two fields this
      // block reads are named rather than cast to `any`. Narrow, not accurate:
      // the node factory in use-steps-to-flow sets ~25 fields, and typing them
      // properly means threading a Node<StepNodeData> generic through the flow
      // module. This at least keeps everything else on `prev` checked.
      const nodeData = prev.data as { step?: StepData; label?: string };
      const updatedStep = { ...nodeData.step, ...data };
      return {
        ...prev,
        data: {
          ...prev.data,
          label: data.name ?? nodeData.label,
          operation_number: updatedStep.operation_number ?? "",
          step: updatedStep,
          isDecisionPoint: updatedStep.is_decision_point,
          decisionType: updatedStep.decision_type,
          isTerminal: updatedStep.is_terminal,
          terminalStatus: updatedStep.terminal_status,
          description: updatedStep.description,
          maxVisits: updatedStep.max_visits,
          expectedDuration: updatedStep.expected_duration,
          scrapRate: updatedStep.scrap_rate != null ? Number(updatedStep.scrap_rate) : null,
          gates: updatedStep.gates ?? [],
          samplingRequired: updatedStep.sampling_required,
          minSamplingRate: updatedStep.min_sampling_rate,
          requiresBatchCompletion: updatedStep.requires_batch_completion,
          passThreshold: updatedStep.pass_threshold,
          sequencingMode: updatedStep.sequencing_mode,
          isOutsideProcess: updatedStep.is_outside_process,
          outsideSupplier: updatedStep.outside_supplier,
          outsideSupplierName: updatedStep.outside_supplier_name,
          outsideSpecialProcess: updatedStep.outside_special_process,
          outsideProcessLeadDays: updatedStep.outside_process_lead_days,
          repairCode: updatedStep.repair_code_code ?? null,
          repairCodeName: updatedStep.repair_code_name ?? null,
          timing: updatedStep.timing ?? undefined,
          labor_model: updatedStep.labor_model ?? undefined,
        },
      };
    });

    setHasChanges(true);
  }, [baseStepsFromSource, initializeLocalSteps]);

  const handleNodeDelete = useCallback((nodeId: string) => {
    initializeLocalSteps();

    setLocalSteps(prev => {
      const steps = prev || baseStepsFromSource;
      return steps.filter(step => String(step.id) !== nodeId);
    });
    setSelectedNode(null);
    setHasChanges(true);
  }, [baseStepsFromSource, initializeLocalSteps]);

  const handleSave = useCallback(async () => {
    if (!processId || !localSteps) {
      if (isDemo) {
        toast.info('Demo mode - changes are not persisted');
        setHasChanges(false);
      }
      return;
    }

    try {
      // Build nodes array from local steps (new graph-based format)
      const nodesPayload = localSteps.map((step, index) => {
        // A node added in the editor carries the negative counter from `nextStepId`;
        // a persisted step carries a UUID. The test used to be "is this a positive
        // number?", which was written when step ids were integers and has been false
        // for every real step since they became UUIDs — `Number("01a1...")` is NaN.
        // So EVERY saved step was sent as a brand-new node with no id, the server
        // created fresh Steps for all of them and unlinked the originals. On a process
        // whose steps have run that surfaced as "Cannot remove steps with execution
        // history"; on one that hadn't, it would have silently forked every step,
        // leaving the substeps, measurements and documents behind on the old rows.
        const asNumber = Number(step.id);
        const isNew = Number.isFinite(asNumber) && asNumber < 0;
        return ({
        id: isNew ? undefined : step.id, // Persisted step: let the server match it
        _temp_id: isNew ? step.id : undefined, // Editor-local id, for mapping edges
        name: step.name,
        operation_number: step.operation_number || '',
        order: index + 1,
        is_entry_point: index === 0 || step.is_entry_point || false,
        description: step.description || '',
        step_type: step.step_type || 'TASK',
        is_decision_point: step.is_decision_point || false,
        decision_type: step.decision_type || '',
        is_terminal: step.is_terminal || false,
        terminal_status: step.terminal_status || '',
        max_visits: step.max_visits,
        expected_duration: step.expected_duration,
        scrap_rate: step.scrap_rate,
        // The step's gates — the whole list (QA sign-off and its assurance, first piece
        // and its scope, quarantine hold, readings in spec, the repeat-visit rule, the
        // floor). A brand-new node without any yet is given the floor by the server.
        ...(step.gates !== undefined ? { gates: step.gates } : {}),
        sampling_required: step.sampling_required || false,
        min_sampling_rate: step.min_sampling_rate,
        requires_batch_completion: step.requires_batch_completion || false,
        pass_threshold: step.pass_threshold,
        sequencing_mode: step.sequencing_mode || 'sequential',
        is_outside_process: step.is_outside_process || false,
        // FK by id — the graph-save applies node keys to the Step directly.
        outside_supplier_id: step.outside_supplier || null,
        // Blank = no special process, so no qualification is checked at send-out.
        outside_special_process: (step.outside_special_process ?? '').trim(),
        // Null = inherit the vendor's, then the tenant's, default turnaround.
        outside_process_lead_days: step.outside_process_lead_days ?? null,
        // A Repair node's code (null on every other step).
        repair_code_id: step.repair_code || null,
        // Null means "inherit the tenant default"; 'off' means this step needs nobody.
        labor_model: step.labor_model ?? null,
        // Nested one-to-one, popped out of the node diff server-side and applied to
        // whichever Step row the save lands on. Omitted entirely when untouched, so a
        // node that never opened the timing section can't blank an existing row.
        ...(step.timing !== undefined ? { timing: step.timing } : {}),
      });
      });

      // Build edges array from local edges (new graph-based format)
      const edgesToProcess = localEdges || [];
      const repairStepIds = new Set(
        localSteps.filter((st) => st.step_type === 'REPAIR').map((st) => String(st.id)),
      );
      const edgesPayload = edgesToProcess.map(edge => {
        // Prefer the explicitly-authored edge_type (set via the edge inspector,
        // stored on edge.data). Fall back to the legacy id-suffix/handle
        // inference for any edge that predates explicit typing.
        const explicit = (edge.data as { edge_type?: string } | undefined)?.edge_type;
        const isEscalation = edge.id.endsWith('-esc');
        const isAlternate = edge.id.endsWith('-alt') || edge.sourceHandle === 'fail';
        const inferred = isEscalation ? 'ESCALATION' : isAlternate ? 'ALTERNATE' : 'DEFAULT';
        if (repairStepIds.has(String(edge.target))) {
          // Into a Repair node: always an offshoot (a DEFAULT edge would put the repair
          // on the main line), with its pre-approval at this check.
          const edited = preApprovalEdits[`${edge.source}->${edge.target}`];
          const stored = (edge.data as { pre_approved?: boolean } | undefined)?.pre_approved;
          return {
            from_step: edge.source,
            to_step: edge.target,
            edge_type: 'ALTERNATE',
            pre_approved: edited ?? stored ?? false,
          };
        }
        return {
          from_step: edge.source,
          to_step: edge.target,
          edge_type: explicit ?? inferred,
        };
      });

      await updateProcess.mutateAsync({
        id: processId,
        data: {
          // Process-level properties
          ...(localProcessProps && {
            name: localProcessProps.name,
            part_type: localProcessProps.part_type,
            is_remanufactured: localProcessProps.is_remanufactured,
          }),
          nodes: nodesPayload,
          edges: edgesPayload,
        } as Parameters<typeof updateProcess.mutateAsync>[0]['data'],
      });

      toast.success('Process saved successfully');
      setHasChanges(false);
      setLocalSteps(null); // Reset to refetch fresh data
      setLocalEdges(null);
      setLocalProcessProps(null);
      setPendingRejectEdges([]); // now persisted in server step_edges; avoid duplicate on refetch
      setPreApprovalEdits({});
    } catch (error) {
      console.error('Failed to save process:', error);
      toast.error('Failed to save process');
    }
  }, [processId, localSteps, localEdges, localProcessProps, isDemo, updateProcess, preApprovalEdits]);

  // Handler to update process-level properties
  const handleProcessPropChange = useCallback((prop: keyof ProcessProps, value: unknown) => {
    initializeLocalSteps(); // Ensure we have local state initialized
    setLocalProcessProps(prev => {
      if (!prev) {
        // Initialize from current process data
        const initial: ProcessProps = {
          name: processWithSteps?.name || '',
          part_type: (processWithSteps?.part_type as string | null) ?? null,
          is_remanufactured: processWithSteps?.is_remanufactured || false,
        };
        return { ...initial, [prop]: value };
      }
      return { ...prev, [prop]: value };
    });
    setHasChanges(true);
  }, [initializeLocalSteps, processWithSteps]);

  const handleReset = useCallback(() => {
    setLocalSteps(null);
    setLocalEdges(null);
    setLocalProcessProps(null);
    setPendingRejectEdges([]);
    setPreApprovalEdits({});
    setHasChanges(false);
    setSelectedNode(null);
  }, []);

  // Track edge changes from the flow canvas
  const handleEdgesChange = useCallback((edges: Edge[]) => {
    // Always capture current edges so we have them for saving
    // But only mark as changed if we're in edit mode with local steps
    const hadPreviousEdges = localEdges !== null;
    setLocalEdges(edges);

    if (editMode && localSteps && hadPreviousEdges) {
      // Only mark changes after initial edge capture
      setHasChanges(true);
    }
  }, [editMode, localSteps, localEdges]);

  // Quick-add reject edge from the step panel. Appends to pendingRejectEdges,
  // which is merged into the canvas's stepEdges source (see mergedStepEdges).
  // Before a dialog on the step panel edits anything hung off a step (measurements,
  // sampling, training, machines, documents, substeps), the draft takes its own copy
  // of the step if another process version shares it — once; after that the draft's
  // copy is returned. A new copy's id replaces the old one everywhere unsaved canvas
  // state holds it, so the next graph save names the draft's row.
  const queryClient = useQueryClient();
  const ensureOwnStep = useCallback(async (stepId: string): Promise<string> => {
    if (!processId || isDemo) return stepId;
    const res = await api.api_Processes_with_steps_draft_step_create(
      { step: stepId },
      { params: { id: processId }, headers: { 'X-CSRFToken': getCookie('csrftoken') } },
    );
    if (!res.copied) return stepId;
    const newId = String(res.step);
    const swap = (id: string) => (id === stepId ? newId : id);
    setLocalSteps((prev) => prev?.map((s) => (s.id === stepId ? { ...s, id: newId } : s)) ?? prev);
    setLocalEdges((prev) => prev?.map((e) => ({ ...e, source: swap(e.source), target: swap(e.target) })) ?? prev);
    setPendingRejectEdges((prev) => prev.map((e) => ({ ...e, from_step: swap(e.from_step), to_step: swap(e.to_step) })));
    setPreApprovalEdits((prev) => Object.fromEntries(Object.entries(prev).map(([k, v]) => {
      const [from, to] = k.split('->');
      return [`${swap(from)}->${swap(to)}`, v];
    })));
    setSelectedNode((prev) => {
      if (!prev || prev.id !== stepId) return prev;
      const data = prev.data as { step?: StepData };
      return { ...prev, id: newId, data: { ...prev.data, step: data.step ? { ...data.step, id: newId } : data.step } };
    });
    await queryClient.invalidateQueries(matchKey(['process-with-steps']));
    toast.info('This draft now has its own copy of the step. Other versions of the process keep theirs.');
    return newId;
  }, [processId, isDemo, queryClient]);

  const handleAddRejectEdge = useCallback((targetId: string) => {
    const sourceId = selectedNode?.id;
    if (!sourceId) return;
    initializeLocalSteps(); // ensure edit state exists so the save path captures edges
    setPendingRejectEdges((prev) =>
      prev.some((e) => e.from_step === sourceId && e.to_step === targetId)
        ? prev
        : [...prev, { from_step: sourceId, to_step: targetId, edge_type: 'ALTERNATE' }],
    );
    setHasChanges(true);
  }, [selectedNode, initializeLocalSteps]);

  // Destinations + existing routes for the selected node's reject picker.
  const rejectInfo = useMemo(() => {
    if (!selectedNode || !editMode || isDemo) return null;
    const sourceId = selectedNode.id;
    const existingTargets = new Set<string>();
    for (const e of localEdges ?? []) {
      if (e.source !== sourceId) continue;
      const isAlt =
        e.sourceHandle === 'fail' ||
        (e.data as { edge_type?: string } | undefined)?.edge_type === 'ALTERNATE' ||
        e.id.endsWith('-alt');
      if (isAlt) existingTargets.add(e.target);
    }
    for (const e of pendingRejectEdges) {
      if (e.from_step === sourceId) existingTargets.add(e.to_step);
    }
    const labelFor = (s: StepData) => s.name || `Step ${s.id}`;
    const byId = new Map(steps.map((s) => [String(s.id), s]));
    const routes = [...existingTargets].map((id) => ({
      id,
      label: byId.get(id) ? labelFor(byId.get(id)!) : id,
    }));
    const destinations = steps
      .filter((s) => {
        const id = String(s.id);
        if (id === sourceId) return false;
        if (existingTargets.has(id)) return false;
        if (s.is_entry_point || s.step_type === 'START') return false;
        return true;
      })
      // Terminal steps (scrap, quarantine, return) first — the natural reject targets.
      .slice()
      .sort(
        (a, b) =>
          Number(!!b.is_terminal) - Number(!!a.is_terminal) ||
          labelFor(a).localeCompare(labelFor(b)),
      )
      .map((s) => ({
        id: String(s.id),
        label: labelFor(s),
        hint: s.is_terminal
          ? (s.terminal_status ? String(s.terminal_status).replace(/_/g, ' ').toLowerCase() : 'terminal')
          : undefined,
      }));
    return { routes, destinations };
  }, [selectedNode, editMode, isDemo, localEdges, pendingRejectEdges, steps]);

  // The repairs the selected step offers (edges to Repair nodes), with whether each
  // is pre-approved here — the check's panel lists them with a tick each.
  const repairInfo = useMemo(() => {
    if (!selectedNode) return [];
    const sourceId = selectedNode.id;
    const byId = new Map(steps.map((st) => [String(st.id), st]));
    return mergedStepEdges
      .filter((e) => e.from_step === sourceId && byId.get(String(e.to_step))?.step_type === 'REPAIR')
      .map((e) => {
        const target = byId.get(String(e.to_step))!;
        return {
          id: String(e.to_step),
          label: target.name || `Step ${e.to_step}`,
          code: target.repair_code_code ?? null,
          preApproved: !!e.pre_approved,
        };
      });
  }, [selectedNode, steps, mergedStepEdges]);

  const handleToggleRepairPreApproval = useCallback((targetId: string, value: boolean) => {
    const sourceId = selectedNode?.id;
    if (!sourceId) return;
    initializeLocalSteps(); // ensure edit state exists so the save path captures it
    setPreApprovalEdits((prev) => ({ ...prev, [`${sourceId}->${targetId}`]: value }));
    setHasChanges(true);
  }, [selectedNode, initializeLocalSteps]);

  const handleApprove = useCallback(async () => {
    if (!processId) return;
    try {
      if (isRegulated) {
        await submitProcess.mutateAsync(processId);
        toast.success('Submitted for approval');
      } else {
        await approveProcess.mutateAsync(processId);
        toast.success('Process approved successfully');
      }
      setEditMode(false);
    } catch (error) {
      console.error('Failed to approve process:', error);
      // The server names what's wrong with the routing; show it.
      toast.error(apiErrorMessage(error)
        ?? (isRegulated ? 'Failed to submit for approval' : 'Failed to approve process'));
    }
  }, [processId, approveProcess, submitProcess, isRegulated]);

  const handleDeprecate = useCallback(async () => {
    if (!processId) return;
    try {
      await deprecateProcess.mutateAsync(processId);
      toast.success('Process deprecated');
    } catch (error) {
      console.error('Failed to deprecate process:', error);
      toast.error('Failed to deprecate process');
    }
  }, [processId, deprecateProcess]);

  const handleDuplicate = useCallback(async () => {
    if (!processId) return;
    try {
      const newProcess = await duplicateProcess.mutateAsync({ id: processId });
      toast.success('Process duplicated - opening copy');
      // Navigate to the new process
      setSelectedProcessId(String(newProcess.id));
    } catch (error) {
      console.error('Failed to duplicate process:', error);
      toast.error('Failed to duplicate process');
    }
  }, [processId, duplicateProcess]);

  // "Propose Change" — the PCR-mediated path. Forks a DRAFT process
  // version and creates a linked PCR row in one transaction; the
  // engineer edits the DRAFT and submits the PCR with the diff
  // attached at the end. Different from Duplicate as Template
  // (which makes an unparented DRAFT with no change-control trail).
  const proposeChange = useProposeProcessChange();
  // The click opens the prefilled request; only "Start change request" creates it
  // (ruling A6, 2026-12-02).
  const [proposeOpen, setProposeOpen] = useState(false);
  const handleProposeChange = useCallback(async (values: ProposeChangeValues) => {
    if (!processId) return;
    try {
      const resp = await proposeChange.mutateAsync({
        targetProcessId: processId,
        // The rest (risk, priority, customer notice) is filled in on the Submit
        // Change Request modal at the end of editing, when they can see what changed.
        title: values.title,
        proposedChange: values.proposedChange,
        justification: values.justification,
      });
      setProposeOpen(false);
      toast.success(`${resp.artifact_number} created — opening draft`, {
        description: 'Make your changes, then submit the PCR for approval.',
      });
      // Navigate to the new DRAFT process editor.
      setSelectedProcessId(resp.draft_process_id);
    } catch (error) {
      console.error('Failed to propose change:', error);
      toast.error('Could not propose change', {
        description: error instanceof Error ? error.message : undefined,
      });
    }
  }, [processId, proposeChange]);

  const processes = processesData?.results || processesData || [];

  // Get current mode info
  const currentModeInfo = DEMO_MODES.find((m) => m.value === demoMode);

  // Get process status and check if editable
  const processStatus = processWithSteps?.status as string | undefined;
  const isProcessEditable = isDemo || processStatus === 'DRAFT';

  // Provenance: is this DRAFT the working copy of an open PCR — or, once implemented,
  // a temporary version, which keeps naming its PCR and end date (it is APPROVED by then).
  const { data: linkedPcr } = usePcrForDraftProcess(
    (processStatus === 'DRAFT' || processWithSteps?.is_temporary) && !isDemo
      ? (processId ?? undefined) : undefined,
  );
  const [submitDialogOpen, setSubmitDialogOpen] = useState(false);
  const { has: hasPerm } = usePermissionSet();
  // Forking a DRAFT + creating a PCR requires both perms (matches
  // viewset `action_permissions`).
  const canProposeChange = hasPerm('add_processchangerequest') && hasPerm('add_processes');
  const canSubmitPcr = hasPerm('change_processchangerequest');

  // Allow editing in template mode (both demo and real DRAFT processes).
  // Status alone isn't enough: editing writes Steps/Processes (authoring tier),
  // so a viewer without change_steps gets the read-only surface even on a DRAFT.
  // The save is a PUT to processes_with_steps, which needs change_processes — without
  // it the editor opened and then every save failed.
  const canEdit =
    (demoMode === 'template' || !isDemo) && isProcessEditable
    && hasPerm('change_steps') && hasPerm('change_processes');
  // Approve / submit / deprecate are POST actions on the process: add_processes.
  const canManageProcess = hasPerm('add_processes');

  // Compute validation for the current process flow
  const validation = useMemo((): ValidationResult => {
    // Get current steps (local if editing, otherwise from source)
    const currentSteps = editMode && localSteps ? localSteps : baseStepsFromSource;

    // Get current edges
    const currentEdges = localEdges || [];

    // Convert steps to Node format for validation.
    //
    // Every field a rule in `process-validation` reads has to be here: this is a
    // projection built for the validator, not the node the canvas renders, so a
    // field left out doesn't read as "unknown" — it reads as absent. Two rules
    // were wrong for exactly that reason until 2026-10-14. `repairCode` was
    // missing, so EVERY Repair step reported "has no repair code" however it was
    // configured, and since validation errors block Save, no process containing a
    // repair step could be saved or approved. `decision_type` was missing, so the
    // AGGREGATE rule silently never fired at all — the quieter half of the same
    // bug, and the reason to add fields here rather than only the one that shouted.
    const nodes: Node[] = currentSteps.map(step => ({
      id: String(step.id),
      type: step.step_type || 'TASK',
      position: { x: 0, y: 0 },
      data: {
        label: step.name,
        name: step.name,
        step_type: step.step_type,
        is_decision_point: step.is_decision_point,
        decision_type: step.decision_type,
        is_terminal: step.is_terminal,
        max_visits: step.max_visits,
        repairCode: step.repair_code_code ?? null,
      },
    }));

    return validateProcessFlow(nodes, currentEdges);
  }, [editMode, localSteps, baseStepsFromSource, localEdges]);

  const hasValidationErrors = !validation.isValid;

  // Build info panel content based on mode
  const infoPanelContent = useMemo(() => {
    if (!isDemo) return null;

    switch (demoMode) {
      case 'workorder':
        return (
          <div className="space-y-2 text-sm">
            <div className="font-medium">{DEMO_WORKORDER_INFO.name}</div>
            <div className="text-muted-foreground">{DEMO_WORKORDER_INFO.description}</div>
            <div className="flex gap-4 text-xs">
              <span>Total Parts: {DEMO_WORKORDER_INFO.totalParts}</span>
              <span>In Progress: {Object.values(DEMO_WORKORDER_PART_COUNTS).reduce((a, b) => a + b, 0) - DEMO_WORKORDER_PART_COUNTS[10] - DEMO_WORKORDER_PART_COUNTS[9]}</span>
            </div>
          </div>
        );

      case 'part-journey':
        return (
          <div className="space-y-2 text-sm">
            <div className="font-medium">Part: {DEMO_PART_INFO.serialNumber}</div>
            <div className="text-muted-foreground">{DEMO_PART_INFO.partType}</div>
            <div className="flex gap-4 text-xs">
              <span>Work Order: {DEMO_PART_INFO.workOrder}</span>
              <Badge variant="secondary">{DEMO_PART_INFO.currentStatus}</Badge>
            </div>
          </div>
        );

      case 'evaluation': {
        const totalParts = Object.values(DEMO_STEP_METRICS).reduce((sum, m) => Math.max(sum, m.totalParts), 0);
        const avgThroughput = Object.values(DEMO_STEP_METRICS).reduce((sum, m) => sum + m.throughput, 0) / Object.keys(DEMO_STEP_METRICS).length;
        return (
          <div className="space-y-2 text-sm">
            <div className="font-medium">Process Performance Analysis</div>
            <div className="flex gap-4 text-xs">
              <span>Total Parts Processed: {totalParts}</span>
              <span>Avg Throughput: {avgThroughput.toFixed(1)}/hr</span>
            </div>
            <div className="text-xs text-orange-600">
              Bottlenecks: Rework (3h), Scrap Decision (4h)
            </div>
          </div>
        );
      }

      case 'qa-checkpoints':
        return (
          <div className="space-y-2 text-sm">
            <div className="font-medium">QA Inspection Points</div>
            <div className="text-muted-foreground">
              2 steps require QA signoff, highlighted below
            </div>
          </div>
        );

      default:
        return null;
    }
  }, [demoMode, isDemo]);

  // Build detail panel for selected node based on mode
  const detailPanelContent = useMemo(() => {
    if (!selectedNode || !isDemo) return null;
    const step = (selectedNode.data as { step?: StepData }).step;
    if (!step) return null;

    const overlayData = (step as StepData & { _overlayData?: Record<string, unknown> })._overlayData || {};

    switch (demoMode) {
      case 'workorder': {
        const partCount = overlayData.partCount as number || 0;
        return (
          <div className="space-y-3">
            <div>
              <Label className="text-xs text-muted-foreground">Parts at Step</Label>
              <div className="text-2xl font-bold">{partCount}</div>
            </div>
            {partCount > 0 && (
              <Button variant="outline" size="sm" className="w-full">
                View Parts List
              </Button>
            )}
          </div>
        );
      }

      case 'part-journey': {
        const journeyVisits = overlayData.journeyVisits as typeof DEMO_PART_JOURNEY || [];
        if (journeyVisits.length === 0) return <div className="text-sm text-muted-foreground">Part did not visit this step</div>;

        return (
          <div className="space-y-3">
            <div>
              <Label className="text-xs text-muted-foreground">Visits</Label>
              <div className="text-lg font-bold">{journeyVisits.length}</div>
            </div>
            {journeyVisits.map((visit, i) => (
              <div key={i} className="text-xs border rounded p-2 space-y-1">
                <div className="flex justify-between">
                  <span>Visit #{visit.visitNumber}</span>
                  {visit.result && (
                    <QualityResultBadge status={visit.result} className="text-xs" />
                  )}
                </div>
                <div className="text-muted-foreground">
                  {visit.entryTime.toLocaleTimeString()} - {visit.exitTime?.toLocaleTimeString() || 'In Progress'}
                </div>
                {visit.operator && <div>Operator: {visit.operator}</div>}
              </div>
            ))}
          </div>
        );
      }

      case 'evaluation': {
        const metrics = overlayData.metrics as typeof DEMO_STEP_METRICS[number];
        const severity = overlayData.bottleneckSeverity as number || 0;
        if (!metrics) return null;

        return (
          <div className="space-y-3">
            {severity >= 0.6 && (
              <Badge variant="destructive" className="mb-2">
                {severity >= 0.8 ? 'Severe Bottleneck' : 'Bottleneck'}
              </Badge>
            )}
            <div className="grid grid-cols-2 gap-3">
              <div>
                <Label className="text-xs text-muted-foreground">Avg Dwell Time</Label>
                <div className="text-lg font-bold">{formatDuration(metrics.avgDwellTime)}</div>
              </div>
              <div>
                <Label className="text-xs text-muted-foreground">Throughput</Label>
                <div className="text-lg font-bold">{metrics.throughput.toFixed(1)}/hr</div>
              </div>
              <div>
                <Label className="text-xs text-muted-foreground">Total Parts</Label>
                <div className="text-lg font-bold">{metrics.totalParts}</div>
              </div>
              {metrics.passRate !== undefined && (
                <div>
                  <Label className="text-xs text-muted-foreground">Pass Rate</Label>
                  <div className="text-lg font-bold text-green-600">{metrics.passRate}%</div>
                </div>
              )}
            </div>
          </div>
        );
      }

      case 'qa-checkpoints':
        return (
          <div className="space-y-3">
            <div className="flex items-center gap-2">
              <div className={`w-3 h-3 rounded-full ${step.requires_qa_signoff ? 'bg-purple-500' : 'bg-muted'}`} />
              <span className="text-sm">QA Signoff Required: {step.requires_qa_signoff ? 'Yes' : 'No'}</span>
            </div>
            <div className="flex items-center gap-2">
              <div className={`w-3 h-3 rounded-full ${step.sampling_required ? 'bg-blue-500' : 'bg-muted'}`} />
              <span className="text-sm">Sampling Required: {step.sampling_required ? 'Yes' : 'No'}</span>
            </div>
            {step.min_sampling_rate !== undefined && step.min_sampling_rate > 0 && (
              <div className="text-sm text-muted-foreground">
                Sampling Rate: {step.min_sampling_rate}%
              </div>
            )}
          </div>
        );

      default:
        return null;
    }
  }, [selectedNode, demoMode, isDemo]);

  return (
    <div className="h-full flex flex-col p-3">
      <Card className="flex-1 flex flex-col min-h-0">
        <CardHeader className="pb-2 pt-4 px-4">
          <div className="flex items-center justify-between">
            <div>
              <div className="flex items-center gap-2">
                <CardTitle>
                  Process Flow {demoMode === 'template' && editMode ? 'Editor' : 'Viewer'}
                </CardTitle>
                {!isDemo && processStatus && (
                  <Badge
                    variant={
                      processStatus === 'APPROVED' ? 'default' :
                      processStatus === 'DEPRECATED' ? 'secondary' :
                      'outline'
                    }
                    className={processStatus === 'DRAFT' ? 'border-amber-500 text-amber-600' : ''}
                  >
                    {processStatus.charAt(0).toUpperCase() + processStatus.slice(1)}
                  </Badge>
                )}
                {!stepsLoading && (
                  <Badge variant="secondary">
                    {steps.length} {steps.length === 1 ? 'step' : 'steps'}
                  </Badge>
                )}
              </div>
              <CardDescription>
                {!isDemo && !isProcessEditable
                  ? processStatus === 'APPROVED'
                    ? 'This process is locked. Propose a change to revise it.'
                    : processStatus === 'PENDING_APPROVAL'
                      ? 'Submitted for approval: locked until its approvers sign.'
                      : 'This process is locked.'
                  : currentModeInfo?.description || 'Visualize manufacturing process steps'}
              </CardDescription>
            </div>
            <div className="flex items-center gap-3">
              {canEdit && (
                <div className="flex items-center gap-2">
                  <Switch
                    id="edit-mode"
                    checked={editMode}
                    onCheckedChange={setEditMode}
                  />
                  <Label htmlFor="edit-mode" className="text-sm">Edit Mode</Label>
                </div>
              )}

              {editMode && (
                <>
                  <DropdownMenu>
                    <DropdownMenuTrigger asChild>
                      <Button variant="outline" size="sm">
                        <Plus className="h-4 w-4 mr-2" />
                        Add Step
                      </Button>
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="end" className="w-56">
                      <DropdownMenuLabel>Step Type</DropdownMenuLabel>
                      <DropdownMenuSeparator />
                      {NODE_TYPE_OPTIONS.map((option) => {
                        const Icon = option.icon;
                        return (
                          <DropdownMenuItem
                            key={option.type}
                            onClick={() => handleAddStep(option.type)}
                          >
                            <Icon className="h-4 w-4 mr-2" />
                            <div className="flex flex-col">
                              <span>{option.label}</span>
                              <span className="text-xs text-muted-foreground">
                                {option.description}
                              </span>
                            </div>
                          </DropdownMenuItem>
                        );
                      })}
                    </DropdownMenuContent>
                  </DropdownMenu>

                  {hasChanges && (
                    <>
                      <Button variant="outline" size="sm" onClick={handleReset} disabled={updateProcess.isPending}>
                        <RotateCcw className="h-4 w-4 mr-2" />
                        Reset
                      </Button>
                      <Button
                        size="sm"
                        onClick={handleSave}
                        disabled={updateProcess.isPending || hasValidationErrors}
                        title={hasValidationErrors ? 'Fix validation errors before saving' : undefined}
                      >
                        {updateProcess.isPending ? (
                          <>
                            <RefreshCw className="h-4 w-4 mr-2 animate-spin" />
                            Saving...
                          </>
                        ) : (
                          <>
                            <Save className="h-4 w-4 mr-2" />
                            Save
                          </>
                        )}
                      </Button>
                    </>
                  )}
                </>
              )}

              <Combobox
                className="w-[350px]"
                contentClassName="w-[350px]"
                value={selectedProcessId || null}
                onChange={(v) => {
                  if (!v) return;
                  setSelectedProcessId(v);
                  setSelectedNode(null);
                  setEditMode(false);
                  setHasChanges(false);
                  setLocalSteps(null);
                }}
                options={[
                  { value: 'demo', label: 'Demo: Remanufacturing Process', group: 'Demo' },
                  ...(processes as { id: string | number; name: string }[]).map((p) => ({
                    value: String(p.id), label: p.name, group: 'Processes',
                  })),
                ]}
                loading={processesLoading}
                placeholder="Select a process..."
                searchPlaceholder="Search processes..."
                emptyText="No process found."
              />

              {/* The way to revise a locked process, where the banner says it is — not
                  only in the ⋮ menu (walk 2026-12-02). */}
              {!isDemo && processId && processStatus === 'APPROVED' && canProposeChange && (
                <Button variant="outline" className="h-9" onClick={() => setProposeOpen(true)}
                        aria-haspopup="dialog" disabled={proposeChange.isPending}>
                  <FileEdit className="mr-2 h-4 w-4" /> Propose change
                </Button>
              )}

              {/* Process Actions */}
              {!isDemo && processId && (
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button variant="outline" size="icon" className="h-9 w-9">
                      <MoreVertical className="h-4 w-4" />
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent align="end">
                    <DropdownMenuLabel>Process Actions</DropdownMenuLabel>
                    <DropdownMenuSeparator />

                    {/* Approve (Simplified) / Submit for approval (Regulated) — only for a
                        draft that isn't a change request's: that one goes through its PCR. */}
                    {canManageProcess && processStatus === 'DRAFT' && !linkedPcr && (
                      <DropdownMenuItem
                        onClick={() => setApproveConfirmOpen(true)}
                        disabled={approveProcess.isPending || submitProcess.isPending
                          || hasChanges || hasValidationErrors}
                      >
                        <ShieldCheck className="h-4 w-4 mr-2 text-green-600" />
                        <div className="flex flex-col">
                          <span>{isRegulated ? 'Submit for approval' : 'Approve'}</span>
                          <span className="text-xs text-muted-foreground">
                            {hasValidationErrors
                              ? 'Fix validation errors first'
                              : hasChanges
                                ? 'Save changes first'
                                : isRegulated
                                  ? 'Send to its approvers to sign'
                                  : 'Lock for production use'}
                          </span>
                        </div>
                      </DropdownMenuItem>
                    )}

                    {/* Deprecate - only for approved */}
                    {canManageProcess && processStatus === 'APPROVED' && (
                      <DropdownMenuItem
                        onClick={handleDeprecate}
                        disabled={deprecateProcess.isPending}
                      >
                        <Archive className="h-4 w-4 mr-2 text-orange-600" />
                        <div className="flex flex-col">
                          <span>Deprecate</span>
                          <span className="text-xs text-muted-foreground">
                            Hide from new work orders
                          </span>
                        </div>
                      </DropdownMenuItem>
                    )}

                    {/* Propose Change - PCR-mediated edit path. Only
                        offered against APPROVED processes; on DRAFTs the
                        engineer is already editing freely. */}
                    {processStatus === 'APPROVED' && canProposeChange && (
                      <DropdownMenuItem
                        onClick={() => setProposeOpen(true)}
                        disabled={proposeChange.isPending}
                      >
                        <FileEdit className="h-4 w-4 mr-2 text-primary" />
                        <div className="flex flex-col">
                          <span>Propose change…</span>
                          <span className="text-xs text-muted-foreground">
                            Start a change request and an editable draft
                          </span>
                        </div>
                      </DropdownMenuItem>
                    )}

                    {/* Duplicate as Template - free clone, no PCR.
                        For making a new process based on this one
                        (e.g., new part_type, new product variant). */}
                    <DropdownMenuItem
                      onClick={handleDuplicate}
                      disabled={duplicateProcess.isPending}
                    >
                      <Copy className="h-4 w-4 mr-2 text-blue-600" />
                      <div className="flex flex-col">
                        <span>Duplicate as Template</span>
                        <span className="text-xs text-muted-foreground">
                          Clone for a new product (no change trail)
                        </span>
                      </div>
                    </DropdownMenuItem>
                  </DropdownMenuContent>
                </DropdownMenu>
              )}
            </div>
          </div>

          {/* Demo Mode Tabs */}
          {isDemo && (
            <div className="mt-2">
              <Tabs value={demoMode} onValueChange={(v) => setDemoMode(v as DemoMode)}>
                <TabsList className="grid w-full grid-cols-5 h-9">
                  {DEMO_MODES.map((mode) => {
                    const Icon = MODE_ICONS[mode.value];
                    return (
                      <TabsTrigger key={mode.value} value={mode.value} className="flex items-center gap-2">
                        <Icon className="h-4 w-4" />
                        <span className="hidden sm:inline">{mode.label}</span>
                      </TabsTrigger>
                    );
                  })}
                </TabsList>
              </Tabs>
            </div>
          )}

          {/* PCR provenance banner */}
          {linkedPcr && (
            <div className="mt-2 p-3 border rounded-md bg-amber-50 dark:bg-amber-950/30 border-amber-300 dark:border-amber-800 flex items-center justify-between gap-3">
              <div className="flex items-center gap-2 text-sm">
                <FileEdit className="h-4 w-4 text-amber-600 dark:text-amber-400" />
                <span>
                  {processWithSteps?.is_temporary ? 'Temporary change' : 'Working draft for'}{' '}
                  <span className="font-mono font-medium">
                    {(linkedPcr as { artifact_number?: string }).artifact_number}
                  </span>
                  {processWithSteps?.is_temporary && (
                    <span className="text-muted-foreground">
                      {' '}— in force{processWithSteps.temporary_until
                        ? ` until ${formatDate(processWithSteps.temporary_until)}`
                        : ''} for the work orders it names only. New work uses the current version.
                    </span>
                  )}
                  {(linkedPcr as { status?: string }).status && (
                    <Badge variant="outline" className="ml-2">
                      {(linkedPcr as { status: string }).status}
                    </Badge>
                  )}
                </span>
              </div>
              <div className="flex items-center gap-2">
                {(linkedPcr as { status?: string }).status === 'DRAFT' && canSubmitPcr && (
                  <Button
                    size="sm"
                    onClick={() => setSubmitDialogOpen(true)}
                  >
                    Submit for approval
                  </Button>
                )}
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => {
                    const id = (linkedPcr as { id?: string }).id;
                    if (id) navigate({ to: `/quality/change-control/pcrs/${id}` });
                  }}
                >
                  View PCR
                </Button>
              </div>
            </div>
          )}
          {/* Approving locks the routing for production: always confirm, and show any
              warnings the editor still has open. Errors block it outright (menu + server). */}
          <ProposeChangeDialog
            open={proposeOpen}
            onOpenChange={setProposeOpen}
            processName={processWithSteps?.name ?? 'this process'}
            processVersion={(processWithSteps as { version?: number } | undefined)?.version ?? null}
            pending={proposeChange.isPending}
            onStart={(values) => void handleProposeChange(values)}
          />
          <AlertDialog open={approveConfirmOpen} onOpenChange={setApproveConfirmOpen}>
            <AlertDialogContent>
              <AlertDialogHeader>
                <AlertDialogTitle>
                  {isRegulated ? 'Submit this routing for approval?' : 'Approve this routing for production?'}
                </AlertDialogTitle>
                <AlertDialogDescription>
                  {isRegulated
                    ? "It goes to its approvers and can't be edited while they review it. Once they sign, work orders can run it; if they reject it, it comes back as a draft."
                    : "Work orders can run it once it's approved, and it can no longer be edited — changes go through a change request."}
                </AlertDialogDescription>
              </AlertDialogHeader>
              {validation.warnings.length > 0 && (
                <div className="space-y-1 rounded-md border border-amber-500/40 bg-amber-500/5 p-3 text-sm">
                  <p className="font-medium">
                    {validation.warnings.length} warning{validation.warnings.length === 1 ? '' : 's'} still open:
                  </p>
                  <ul className="list-disc space-y-0.5 pl-5 text-xs text-muted-foreground">
                    {validation.warnings.map((w, i) => <li key={i}>{w.message}</li>)}
                  </ul>
                </div>
              )}
              <AlertDialogFooter>
                <AlertDialogCancel>Cancel</AlertDialogCancel>
                <AlertDialogAction onClick={() => void handleApprove()}>
                  {isRegulated
                    ? (validation.warnings.length > 0 ? 'Submit anyway' : 'Submit')
                    : (validation.warnings.length > 0 ? 'Approve anyway' : 'Approve')}
                </AlertDialogAction>
              </AlertDialogFooter>
            </AlertDialogContent>
          </AlertDialog>
          {linkedPcr && (
            <SubmitPcrDialog
              open={submitDialogOpen}
              onOpenChange={setSubmitDialogOpen}
              pcr={linkedPcr as Parameters<typeof SubmitPcrDialog>[0]['pcr']}
            />
          )}

          {/* Mode Info Panel */}
          {infoPanelContent && (
            <div className="mt-2 p-2 bg-muted/50 rounded-md text-sm">
              {infoPanelContent}
            </div>
          )}
        </CardHeader>

        <CardContent className="flex-1 flex gap-3 p-0 px-4 pb-4 min-h-0">
          <div className="flex-1 border rounded-lg overflow-hidden bg-background">
            {!isDemo && stepsLoading ? (
              <div className="flex items-center justify-center h-full">
                <Skeleton className="h-32 w-64" />
              </div>
            ) : steps.length === 0 ? (
              <div className="flex items-center justify-center h-full text-muted-foreground flex-col gap-4">
                <p>No steps defined for this process</p>
                {editMode && (
                  <DropdownMenu>
                    <DropdownMenuTrigger asChild>
                      <Button size="sm">
                        <Plus className="h-4 w-4 mr-2" />
                        Add First Step
                      </Button>
                    </DropdownMenuTrigger>
                    <DropdownMenuContent className="w-56">
                      <DropdownMenuLabel>Step Type</DropdownMenuLabel>
                      <DropdownMenuSeparator />
                      {NODE_TYPE_OPTIONS.map((option) => {
                        const Icon = option.icon;
                        return (
                          <DropdownMenuItem
                            key={option.type}
                            onClick={() => handleAddStep(option.type)}
                          >
                            <Icon className="h-4 w-4 mr-2" />
                            <div className="flex flex-col">
                              <span>{option.label}</span>
                              <span className="text-xs text-muted-foreground">
                                {option.description}
                              </span>
                            </div>
                          </DropdownMenuItem>
                        );
                      })}
                    </DropdownMenuContent>
                  </DropdownMenu>
                )}
              </div>
            ) : (
              <ReactFlowProvider>
                { }
                <FlowCanvas
                  steps={steps}
                  stepEdges={mergedStepEdges}
                  selectedNode={selectedNode}
                  onNodeClick={onNodeClick}
                  onPaneClick={onPaneClick}
                  onDeleteNode={handleNodeDelete}
                  onEdgesChange={handleEdgesChange}
                  editable={editMode}
                  demoMode={isDemo ? demoMode : undefined}
                />
              </ReactFlowProvider>
            )}
          </div>

          {/* Right Panel - Step editor or Process settings */}
          {(selectedNode || (editMode && !isDemo)) && (
            <div className="w-80 shrink-0 space-y-3 overflow-y-auto min-h-0">
              {/* Validation Panel - show when editing */}
              {editMode && !isDemo && (
                <ValidationPanel
                  validation={validation}
                  onSelectNode={(nodeId) => {
                    // Find the node and select it
                    const step = (localSteps || baseStepsFromSource).find(s => String(s.id) === nodeId);
                    if (step) {
                      setSelectedNode({
                        id: nodeId,
                        type: step.step_type || 'TASK',
                        position: { x: 0, y: 0 },
                        data: { ...step, label: step.name },
                      });
                    }
                  }}
                />
              )}

              {selectedNode ? (
                // Step is selected - show step editor
                demoMode === 'template' || !isDemo ? (
                  <StepEditorPanel
                    node={selectedNode}
                    onUpdate={handleNodeUpdate}
                    onDelete={handleNodeDelete}
                    onClose={() => setSelectedNode(null)}
                    editable={editMode}
                    processId={processId}
                    rejectDestinations={rejectInfo?.destinations}
                    rejectRoutes={rejectInfo?.routes}
                    onAddRejectEdge={handleAddRejectEdge}
                    repairRoutes={repairInfo}
                    onToggleRepairPreApproval={editMode && !isDemo ? handleToggleRepairPreApproval : undefined}
                    onEnsureOwnStep={editMode && !isDemo ? ensureOwnStep : undefined}
                  />
                ) : (
                  <Card>
                    <CardHeader className="pb-3">
                      <div className="flex items-start justify-between">
                        <div>
                          <CardTitle className="text-lg">
                            {(selectedNode.data as { label?: string }).label}
                          </CardTitle>
                          <CardDescription>
                            {currentModeInfo?.label} Details
                          </CardDescription>
                        </div>
                        <Button
                          variant="ghost"
                          size="icon"
                          className="h-8 w-8 -mr-2 -mt-1"
                          onClick={() => setSelectedNode(null)}
                        >
                          <X className="h-4 w-4" />
                        </Button>
                      </div>
                    </CardHeader>
                    <CardContent>
                      {detailPanelContent}
                    </CardContent>
                  </Card>
                )
              ) : (
                // No step selected in edit mode - show process settings
                <Card>
                  <CardHeader className="pb-3">
                    <div className="flex items-center gap-2">
                      <Settings className="h-5 w-5" />
                      <div>
                        <CardTitle className="text-lg">Process Settings</CardTitle>
                        <CardDescription>Configure process properties</CardDescription>
                      </div>
                    </div>
                  </CardHeader>
                  <CardContent className="space-y-4">
                    {/* Process Name */}
                    <div className="space-y-1.5">
                      <Label htmlFor="process-name">Name</Label>
                      <Input
                        id="process-name"
                        value={localProcessProps?.name ?? processWithSteps?.name ?? ''}
                        onChange={(e) => handleProcessPropChange('name', e.target.value)}
                        placeholder="Process name"
                      />
                    </div>

                    {/* Part Type */}
                    <div className="space-y-1.5">
                      <Label htmlFor="part-type">Part Type</Label>
                      <Select
                        value={String(localProcessProps?.part_type ?? processWithSteps?.part_type ?? '')}
                        onValueChange={(v) => handleProcessPropChange('part_type', v)}
                      >
                        <SelectTrigger id="part-type">
                          <SelectValue placeholder="Select part type..." />
                        </SelectTrigger>
                        <SelectContent>
                          {(partTypes as { id: string; name: string }[]).map((pt) => (
                            <SelectItem key={pt.id} value={pt.id.toString()}>
                              {pt.name}
                            </SelectItem>
                          ))}
                        </SelectContent>
                      </Select>
                    </div>

                    <Separator />

                    {/* Is Remanufactured */}
                    <div className="flex items-center justify-between">
                      <div className="space-y-0.5">
                        <Label htmlFor="is-reman">Remanufacturing</Label>
                        <p className="text-xs text-muted-foreground">Process handles used/core parts</p>
                      </div>
                      <Switch
                        id="is-reman"
                        checked={localProcessProps?.is_remanufactured ?? processWithSteps?.is_remanufactured ?? false}
                        onCheckedChange={(checked) => handleProcessPropChange('is_remanufactured', checked)}
                      />
                    </div>

                    <Separator />

                    {/* Read-only info */}
                    <div className="text-xs text-muted-foreground space-y-1">
                      <p><span className="font-medium">Steps:</span> {steps.length}</p>
                      <p><span className="font-medium">Status:</span> {processStatus ?? 'Unknown'}</p>
                    </div>
                  </CardContent>
                </Card>
              )}
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
