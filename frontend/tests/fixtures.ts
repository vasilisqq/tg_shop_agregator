import type { Page } from '@playwright/test'
import type { Channel, ProductDetail } from '../src/types'

export const channels: Channel[] = [
  { id: '-1001234567890', title: 'Архив гардероба', username: 'wardrobe_archive' },
  { id: '-1001234567891', title: 'Вторая история', username: 'second_story' },
]

function image(color: string, background: string) {
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="600" height="750" viewBox="0 0 600 750">
    <rect width="600" height="750" fill="${background}"/>
    <path d="M226 146 153 179 71 348 142 388 185 311 171 611Q300 635 429 611L415 311 458 388 529 348 447 179 374 146 332 168H268Z" fill="${color}"/>
    <path d="m226 146 44 59 30-34 30 34 44-59M300 171v450M198 429h60v79h-60m144-79h60v79h-60" fill="none" stroke="#ffffff" stroke-opacity=".3" stroke-width="3"/>
    <path d="m272 90 28-17 28 17m-28-17V56c0-17 26-17 26 0" fill="none" stroke="#8b8275" stroke-width="6"/>
    <path d="m226 146 74-56 74 56" fill="none" stroke="#8b8275" stroke-width="6"/>
  </svg>`
  return `data:image/svg+xml,${encodeURIComponent(svg)}`
}

export const products: ProductDetail[] = [
  {
    id: '10000000-0000-4000-8000-000000000001',
    title: 'Винтажная куртка', description: 'Плотный хлопок, свободный крой. Все детали — в оригинальной публикации.',
    size: 'L', price: { kind: 'fixed', amount_minor: '7200', currency: 'EUR', raw: '72 €' },
    original_price: { kind: 'fixed', amount_minor: '10000', currency: 'EUR', raw: '100 €' },
    photos: [
      { photo_id: '9007199254740995', message_id: 10, url: image('#5a6750', '#e4e2db') },
      { photo_id: '9007199254740996', message_id: 11, url: image('#46533c', '#e0dfd6') },
    ],
    channel: channels[0]!, source_url: 'https://t.me/wardrobe_archive/10',
    source_text: 'Куртка из хлопка. Размер L, 100 €. По всем вопросам @seller.',
    published_at: '2026-11-07T10:00:00Z', updated_at: '2026-11-08T10:00:00Z',
  },
  {
    id: '10000000-0000-4000-8000-000000000002',
    title: 'Рубашка из плотного хлопка', description: null, size: null,
    price: { kind: 'fixed', amount_minor: '499950', currency: 'RUB', raw: null }, original_price: null,
    photos: [{ photo_id: '202', message_id: 20, url: 'https://images.example.test/missing.jpg' }],
    channel: channels[1]!, source_url: 'https://t.me/second_story/20',
    source_text: 'Рубашка, 4999,50 ₽',
    published_at: '2026-11-06T10:00:00Z', updated_at: '2026-11-06T10:00:00Z',
  },
  {
    id: '10000000-0000-4000-8000-000000000003',
    title: 'Брюки', description: null, size: 'M',
    price: { kind: 'unknown', amount_minor: null, currency: null, raw: '3000' }, original_price: null,
    photos: [], channel: channels[0]!, source_url: 'https://t.me/wardrobe_archive/30',
    source_text: 'Брюки M, 3000',
    published_at: '2026-11-05T10:00:00Z', updated_at: '2026-11-05T10:00:00Z',
  },
]

export interface CatalogState {
  failing?: boolean
  empty?: boolean
  removed?: boolean
  products?: ProductDetail[]
}

export async function mockCatalog(page: Page, state: CatalogState = {}) {
  await page.route('https://telegram.org/**', (route) => route.fulfill({ body: '', contentType: 'text/javascript' }))
  await page.route('https://images.example.test/**', (route) => route.abort())
  await page.route('**/api/v1/**', async (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === '/api/v1/channels') return route.fulfill({ json: channels })
    if (state.failing) return route.fulfill({ status: 503, json: { detail: 'Unavailable' } })
    let available = state.empty ? [] : (state.products ?? products)
      .filter((_, index) => !state.removed || index !== 0)
    if (url.pathname.startsWith('/api/v1/products/')) {
      const product = available.find((item) => item.id === url.pathname.split('/').at(-1))
      return product ? route.fulfill({ json: product }) : route.fulfill({ status: 404, json: { detail: 'Deleted' } })
    }
    const query = url.searchParams.get('q')?.toLocaleLowerCase().trim()
    const channel = url.searchParams.get('channel_id')
    if (query) available = available.filter((product) => product.title.toLocaleLowerCase().includes(query))
    if (channel) available = available.filter((product) => product.channel.id === channel)
    if (query || channel || state.empty || state.removed) {
      return route.fulfill({ json: { items: available, next_cursor: null } })
    }
    return route.fulfill({ json: url.searchParams.has('cursor')
      ? { items: available.slice(1), next_cursor: null }
      : { items: available.slice(0, 2), next_cursor: 'page-2' } })
  })
}
