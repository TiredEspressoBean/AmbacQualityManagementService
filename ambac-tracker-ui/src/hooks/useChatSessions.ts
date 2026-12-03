import { useQuery, queryOptions, useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api/generated";
import { CATALOG_LIMIT } from "@/lib/api/list-limits";
import { getCookie } from "@/lib/utils";

export const CHAT_SESSIONS_QUERY_KEY = ["chatSessions"] as const;

const csrfHeaders = () => ({
  headers: { "X-CSRFToken": getCookie("csrftoken") },
});

// Infer types from the API
type CreateChatSessionInput = Parameters<typeof api.api_ChatSessions_create>[0];
type CreateChatSessionResponse = Awaited<ReturnType<typeof api.api_ChatSessions_create>>;

type UpdateChatSessionInput = Parameters<typeof api.api_ChatSessions_partial_update>[0];
type UpdateChatSessionConfig = Parameters<typeof api.api_ChatSessions_partial_update>[1];
type UpdateChatSessionParams = UpdateChatSessionConfig["params"];
type UpdateChatSessionResponse = Awaited<ReturnType<typeof api.api_ChatSessions_partial_update>>;

type UpdateChatSessionVariables = {
  id: UpdateChatSessionParams["id"];
  data: UpdateChatSessionInput;
};

export const chatSessionsOptions = () => queryOptions({
  queryKey: CHAT_SESSIONS_QUERY_KEY,
  // Whole: the sidebar lists the user's sessions with no pager, and drops archived
  // ones after fetching — a page of 25 could leave fewer than that showing.
  queryFn: () => api.api_ChatSessions_list({ queries: { limit: CATALOG_LIMIT } }),
});

/**
 * Hook to list all chat sessions for the current user
 */
export function useChatSessions() {
  return useQuery(chatSessionsOptions());
}

/**
 * Hook to create a new chat session
 */
export function useCreateChatSession() {
  const queryClient = useQueryClient();

  return useMutation<CreateChatSessionResponse, unknown, CreateChatSessionInput>({
    mutationFn: (data) =>
      api.api_ChatSessions_create(data, csrfHeaders()),
    onSuccess: () => {
      queryClient.invalidateQueries(chatSessionsOptions());
    },
  });
}

/**
 * Hook to update a chat session (e.g., rename)
 */
export function useUpdateChatSession() {
  const queryClient = useQueryClient();

  return useMutation<UpdateChatSessionResponse, unknown, UpdateChatSessionVariables>({
    mutationFn: ({ id, data }) =>
      api.api_ChatSessions_partial_update(data, { params: { id }, ...csrfHeaders() }),
    onSuccess: () => {
      queryClient.invalidateQueries(chatSessionsOptions());
    },
  });
}

/**
 * Hook to delete a chat session
 */
export function useDeleteChatSession() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (id: number) => api.api_ChatSessions_destroy(undefined, { params: { id }, ...csrfHeaders() }),
    onSuccess: () => {
      queryClient.invalidateQueries(chatSessionsOptions());
    },
  });
}

/**
 * Hook to archive a chat session
 */
export function useArchiveChatSession() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (id: number) => api.api_ChatSessions_archive_create(undefined, { params: { id }, ...csrfHeaders() }),
    onSuccess: () => {
      queryClient.invalidateQueries(chatSessionsOptions());
    },
  });
}

/**
 * Hook to unarchive a chat session
 */
export function useUnarchiveChatSession() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (id: number) => api.api_ChatSessions_unarchive_create(undefined, { params: { id }, ...csrfHeaders() }),
    onSuccess: () => {
      queryClient.invalidateQueries(chatSessionsOptions());
    },
  });
}
