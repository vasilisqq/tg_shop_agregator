import type { Price, PriceAmount } from '../types'

export function formatPrice(price: Price): string {
  if (price.kind === 'on_request') return 'По запросу'
  if (price.kind === 'unknown') return price.raw?.trim() || 'Цена уточняется'
  if (price.kind !== 'fixed' || price.amount_minor === null || price.currency === null) {
    return 'Цена уточняется'
  }
  return [
    { amount_minor: price.amount_minor, currency: price.currency },
    ...(price.alternatives ?? []),
  ].map(formatAmount).join(' / ')
}

function formatAmount(price: PriceAmount): string {
  // Все поддерживаемые валюты имеют две дробные цифры. BIGINT не превращаем в Number.
  const minor = BigInt(price.amount_minor)
  const fraction = minor % 100n
  const formatter = new Intl.NumberFormat('ru-RU', {
    style: 'currency',
    currency: price.currency,
    minimumFractionDigits: fraction === 0n ? 0 : 2,
    maximumFractionDigits: 2,
  })
  return formatter.formatToParts(minor / 100n)
    .map((part) => part.type === 'fraction' ? fraction.toString().padStart(2, '0') : part.value)
    .join('')
}

export function discountPercent(price: Price, original: Price | null): number | null {
  if (price.kind !== 'fixed' || original?.kind !== 'fixed' ||
      price.amount_minor === null || original.amount_minor === null ||
      price.currency !== original.currency) return null
  const before = BigInt(original.amount_minor)
  const after = BigInt(price.amount_minor)
  if (before === 0n || after >= before) return null
  const percent = Number((before - after) * 100n / before)
  return percent > 0 ? percent : null
}

export function formatDate(value: string, full = false): string {
  return new Intl.DateTimeFormat('ru-RU', {
    day: 'numeric', month: full ? 'long' : 'short',
    ...(full ? { year: 'numeric' } as const : {}),
  }).format(new Date(value))
}

export function productCount(count: number): string {
  const last = count % 10
  const tens = count % 100
  const word = last === 1 && tens !== 11 ? 'вещь'
    : last >= 2 && last <= 4 && (tens < 12 || tens > 14) ? 'вещи' : 'вещей'
  return `${count} ${word}`
}
