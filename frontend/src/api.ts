import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message)
  }
}

export async function api<T>(path: string, options: { method?: string; body?: unknown; signal?: AbortSignal } = {}) {
  const response = await fetch('/api/v1' + path, {
    method: options.method,
    credentials: 'same-origin',
    headers: {
      'X-AutoTube-Dashboard': '1',
      ...(options.body === undefined ? {} : { 'Content-Type': 'application/json' }),
    },
    body: options.body === undefined ? undefined : JSON.stringify(options.body),
    signal: options.signal,
    cache: 'no-store',
  })
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}))
    const detail = payload.detail
    const message = typeof detail === 'string' ? detail : detail?.message
      ?? (Array.isArray(detail) ? detail.map((error) => error.msg).join(' ') : null)
    throw new ApiError(response.status, message || ('Request failed (' + response.status + ').'))
  }
  return (response.status === 204 ? undefined : await response.json()) as T
}

export const sessionPath = '/dashboard/session'
export type Session = { authenticated: boolean; configured: boolean }

export function useData<T>(path: string, interval: number | false = false, enabled = true) {
  const client = useQueryClient()
  return useQuery({
    queryKey: [path],
    enabled,
    refetchInterval: interval,
    retry: false,
    queryFn: async ({ signal }) => {
      try {
        return await api<T>(path, { signal })
      } catch (error) {
        if (error instanceof ApiError && error.status === 401 && path !== sessionPath) {
          void client.invalidateQueries({ queryKey: [sessionPath] })
        }
        throw error
      }
    },
  })
}

export function useAction<Variables, Data>(action: (variables: Variables) => Promise<Data>) {
  const client = useQueryClient()
  return useMutation({
    mutationFn: action,
    onSettled: async () => {
      await client.invalidateQueries({ predicate: (query) => query.queryKey[0] !== sessionPath })
    },
    onError: (error) => {
      if (error instanceof ApiError && error.status === 401) {
        void client.invalidateQueries({ queryKey: [sessionPath] })
      }
    },
  })
}
