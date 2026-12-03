import { useQuery, queryOptions } from "@tanstack/react-query";
import { api } from "@/lib/api/generated.ts";
import { CATALOG_LIMIT } from "@/lib/api/list-limits";
import type { components, operations } from "@/lib/api/generated-types";

type DocumentsListQueries = NonNullable<operations["api_Documents_list"]["parameters"]["query"]>;
type DocumentsListResponse = components["schemas"]["PaginatedDocumentsList"];

// Optional config for advanced cases (headers, etc.)
type ListHookConfig = {
  headers?: Record<string, string>;
};

export const documentsOptions = (queries?: DocumentsListQueries, config?: ListHookConfig) =>
  queryOptions({
    queryKey: ["document", queries, config] as const,
    queryFn: () =>
      api.api_Documents_list(
        // Callers ask for one record's documents (order, step, CAPA, part), shown whole
        // with no pager: the default page of 25 could leave a controlled document off
        // the list (audit 2026-12-03). The documents list page sends its own limit.
        { queries: { limit: CATALOG_LIMIT, ...queries }, ...config },
      ) as Promise<DocumentsListResponse>,
  });

export const documentsMetadataOptions = () =>
  queryOptions({
    queryKey: ["metadata", "Documents", "Documents"] as const,
    queryFn: () => api.api_Documents_metadata_retrieve(),
  });

export function useRetrieveDocuments(
  queries?: DocumentsListQueries,
  config?: ListHookConfig,
  options?: Omit<ReturnType<typeof documentsOptions>, "queryKey" | "queryFn">
) {
  return useQuery({
    ...documentsOptions(queries, config),
    ...options,
  });
}
