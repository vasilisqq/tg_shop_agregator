import type { Channel, ProductDetail, ProductPage } from '../types'

export class ApiError extends Error {
  constructor(message: string, readonly status = 0) {
    super(message)
    this.name = 'ApiError'
  }
}

async function request<T>(path: string, signal?: AbortSignal): Promise<T> {
  const controller = new AbortController()
  const abort = () => controller.abort()
  signal?.addEventListener('abort', abort, { once: true })
  if (signal?.aborted) controller.abort()
  let timedOut = false
  const timeout = window.setTimeout(() => {
    timedOut = true
    controller.abort()
  }, 15_000)

  try {
    const response = await fetch(`/api/v1${path}`, {
      signal: controller.signal,
      headers: { Accept: 'application/json' },
    })
    if (!response.ok) {
      throw new ApiError(
        response.status === 404
          ? 'Товар больше недоступен.'
          : 'Не удалось получить данные. Попробуйте ещё раз.',
        response.status,
      )
    }
    if (!response.headers.get('content-type')?.includes('application/json')) {
      throw new ApiError('Не удалось прочитать ответ сервера. Попробуйте ещё раз.')
    }
    return (await response.json()) as T
  } catch (error) {
    if (signal?.aborted) throw error
    if (error instanceof ApiError) throw error
    throw new ApiError(
      timedOut
        ? 'Сервер отвечает слишком долго. Попробуйте ещё раз.'
        : 'Не удалось подключиться к каталогу. Проверьте соединение.',
    )
  } finally {
    window.clearTimeout(timeout)
    signal?.removeEventListener('abort', abort)
  }
}

export function getProducts(
  q: string,
  channelId: string,
  cursor: string | null,
  signal: AbortSignal,
): Promise<ProductPage> {
  const params = new URLSearchParams({ limit: '24' })
  if (q.trim()) params.set('q', q.trim())
  if (channelId) params.set('channel_id', channelId)
  if (cursor) params.set('cursor', cursor)
  return request(`/products?${params}`, signal)
}

export const getChannels = (signal: AbortSignal) => request<Channel[]>('/channels', signal)
export const getProduct = (id: string, signal: AbortSignal) =>
  request<ProductDetail>(`/products/${encodeURIComponent(id)}`, signal)

export function retryRequest(failures: number, error: Error): boolean {
  if (error instanceof ApiError && error.status >= 400 && error.status < 500) return false
  return failures < 1
}
