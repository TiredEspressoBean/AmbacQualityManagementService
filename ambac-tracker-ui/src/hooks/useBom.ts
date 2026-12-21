// Hooks for authoring a part type's Bill of Materials inline on the Part Type form.
// Editing model (mirrors the backend): DRAFT BOMs edit in place; a RELEASED BOM is
// immutable — spin a new revision (a fresh DRAFT copy) to change it.
import { useMutation, useQuery, useQueryClient, queryOptions } from "@tanstack/react-query";
import { toast } from "sonner";
import { api } from "@/lib/api/generated";
import { apiErrorMessage } from "@/lib/api/describeApiError";

type BomPick = { status?: string | null; version?: number | null };

/** Pick the BOM to work on for a part type: an editable DRAFT if one exists, else the
 *  one in force (RELEASED, newest version — the server's BOM.in_force), else the newest.
 *  By version, never by revision: a new version copies the revision text, so the
 *  revision can't tell a BOM from its successor. The one picker — the Part Type BOM
 *  panel reads it too. */
export function pickEffectiveBom<T extends BomPick>(boms: T[]): T | undefined {
  if (!boms.length) return undefined;
  const byVersionDesc = (a: T, b: T) => (b.version ?? 0) - (a.version ?? 0);
  const draft = boms.filter((b) => b.status === "DRAFT").sort(byVersionDesc);
  if (draft.length) return draft[0];
  const released = boms.filter((b) => b.status === "RELEASED").sort(byVersionDesc);
  if (released.length) return released[0];
  return [...boms].sort(byVersionDesc)[0];
}

const BOMS_KEY = "BOMs" as const;

/** A part type's ASSEMBLY BOMs — what it's built to. A core's DISASSEMBLY BOM isn't. */
export const bomsListOptions = (partTypeId?: string | null) =>
  queryOptions({
    queryKey: [BOMS_KEY, "list", { part_type: partTypeId, bom_type: "ASSEMBLY" }] as const,
    // partTypeId! is safe: every caller gates on `enabled: !!partTypeId`.
    queryFn: () =>
      api.api_BOMs_list({ queries: { part_type: partTypeId!, bom_type: "ASSEMBLY", limit: 100 } }),
  });

export const bomDetailOptions = (id?: string) =>
  queryOptions({
    queryKey: [BOMS_KEY, "detail", id] as const,
    // id! is safe: callers gate on `enabled: !!chosen?.id`.
    queryFn: () => api.api_BOMs_retrieve({ params: { id: id! } }),
  });

/** The effective BOM (with nested lines) for a part type — for allocating BOM lines to
 *  process steps from the flow editor. `isDraft` gates whether lines can be edited. */
export function useEffectiveBom(partTypeId?: string | null) {
  const list = useQuery({ ...bomsListOptions(partTypeId), enabled: !!partTypeId });
  const chosen = pickEffectiveBom(list.data?.results ?? []);
  const detail = useQuery({ ...bomDetailOptions(chosen?.id), enabled: !!chosen?.id });
  return {
    bom: detail.data,
    chosen,
    isDraft: chosen?.status === "DRAFT",
    isLoading: list.isLoading || detail.isLoading,
  };
}

function useInvalidateBoms() {
  const qc = useQueryClient();
  return () => qc.invalidateQueries({ predicate: (q) => q.queryKey[0] === BOMS_KEY });
}

/** Create a DRAFT ASSEMBLY BOM for a part type (when none exists yet). */
export function useCreateBom() {
  const invalidate = useInvalidateBoms();
  return useMutation({
    mutationFn: (partTypeId: string) =>
      api.api_BOMs_create({
        part_type: partTypeId, bom_type: "ASSEMBLY", revision: "A",
      }),
    onSuccess: () => { invalidate(); toast.success("Draft BOM created"); },
    onError: (e: any) => toast.error(apiErrorMessage(e) ?? "Couldn't create BOM"),
  });
}

/** Release a DRAFT BOM for production use. */
export function useReleaseBom() {
  const invalidate = useInvalidateBoms();
  return useMutation({
    mutationFn: (bomId: string) =>
      api.api_BOMs_release_create(undefined, { params: { id: bomId } }),
    onSuccess: () => { invalidate(); toast.success("BOM released"); },
    onError: (e: any) => toast.error(apiErrorMessage(e) ?? "Couldn't release BOM"),
  });
}

/** Start a new DRAFT revision of a RELEASED/OBSOLETE BOM (copies its lines). */
export function useCreateBomRevision() {
  const invalidate = useInvalidateBoms();
  return useMutation({
    mutationFn: (bomId: string) =>
      api.api_BOMs_revisions_create(
        { change_description: "Edited from Part Type form" },
        { params: { id: bomId } }),
    onSuccess: () => { invalidate(); toast.success("New draft revision started"); },
    onError: (e: any) => toast.error(apiErrorMessage(e) ?? "Couldn't create revision"),
  });
}

/** Add a line to a DRAFT BOM. */
export function useCreateBomLine() {
  const invalidate = useInvalidateBoms();
  return useMutation({
    mutationFn: (body: Parameters<typeof api.api_BOMLines_create>[0]) =>
      api.api_BOMLines_create(body),
    onSuccess: () => { invalidate(); toast.success("Line added"); },
    onError: (e: any) => toast.error(bomLineError(e) ?? "Couldn't add line"),
  });
}

/** Edit a DRAFT BOM line. */
export function useUpdateBomLine() {
  const invalidate = useInvalidateBoms();
  return useMutation({
    mutationFn: ({ id, ...body }: { id: string } & Record<string, unknown>) =>
      api.api_BOMLines_partial_update(body, { params: { id } }),
    onSuccess: () => { invalidate(); toast.success("Line updated"); },
    onError: (e: any) => toast.error(bomLineError(e) ?? "Couldn't update line"),
  });
}

/** Remove a line from a DRAFT BOM. */
export function useDeleteBomLine() {
  const invalidate = useInvalidateBoms();
  return useMutation({
    mutationFn: (id: string) =>
      api.api_BOMLines_destroy(undefined, { params: { id } }),
    onSuccess: () => { invalidate(); toast.success("Line removed"); },
    onError: () => toast.error("Couldn't remove line"),
  });
}

/** Surface the "exactly one of component_type / material" validation message. */
function bomLineError(e: any): string | undefined {
  const d = e?.response?.data;
  if (!d) return undefined;
  if (typeof d.detail === "string") return d.detail;
  const firstArr = Object.values(d).find((v) => Array.isArray(v)) as string[] | undefined;
  return firstArr?.[0];
}
