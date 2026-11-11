import { useSyncExternalStore } from 'react'

const navigationEvent = 'tg-market:navigate'

function subscribe(callback: () => void) {
  window.addEventListener('popstate', callback)
  window.addEventListener(navigationEvent, callback)
  return () => {
    window.removeEventListener('popstate', callback)
    window.removeEventListener(navigationEvent, callback)
  }
}

function updateUrl(values: Record<string, string | null>, push = false, state = history.state) {
  const url = new URL(location.href)
  for (const [key, value] of Object.entries(values)) {
    if (value) url.searchParams.set(key, value)
    else url.searchParams.delete(key)
  }
  if (push) history.pushState(state, '', url)
  else history.replaceState(state, '', url)
  window.dispatchEvent(new Event(navigationEvent))
}

export function productUrl(id: string): string {
  const url = new URL(location.pathname, location.origin)
  const current = new URLSearchParams(location.search)
  for (const key of ['q', 'channel_id']) {
    const value = current.get(key)
    if (value) url.searchParams.set(key, value)
  }
  url.searchParams.set('product', id)
  return `${url.pathname}${url.search}`
}

export function shareProductUrl(id: string): string {
  const url = new URL(location.pathname, location.origin)
  url.searchParams.set('product', id)
  return url.toString()
}

export function openProduct(id: string): void {
  updateUrl({ product: id }, true, { tgMarketProduct: true })
}

export function closeProduct(): void {
  if (history.state?.tgMarketProduct) history.back()
  else updateUrl({ product: null })
}

export function showChannel(channelId: string): void {
  updateUrl({ product: null, q: null, channel_id: channelId }, false, null)
  document.getElementById('catalog')?.scrollIntoView({ block: 'start' })
}

export function setFilters(q: string, channelId: string): void {
  updateUrl({ q, channel_id: channelId })
}

export function useCatalogLocation() {
  const search = useSyncExternalStore(subscribe, () => location.search)
  const params = new URLSearchParams(search)
  return {
    q: (params.get('q') || '').slice(0, 200),
    channelId: params.get('channel_id') || '',
    productId: params.get('product'),
  }
}
