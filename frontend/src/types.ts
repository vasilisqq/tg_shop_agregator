export interface Channel {
  id: string
  title: string
  username: string | null
}

export type Currency = 'RUB' | 'EUR' | 'USD' | 'GBP' | 'BYN' | 'KZT' | 'UAH'

export interface PriceAmount {
  amount_minor: string
  currency: Currency
}

export interface Price {
  kind: 'fixed' | 'on_request' | 'unknown'
  amount_minor: string | null
  currency: Currency | null
  raw: string | null
  alternatives?: PriceAmount[]
}

export interface Photo {
  photo_id: string
  message_id: number
  url: string | null
}

export interface Product {
  id: string
  title: string
  description: string | null
  size: string | null
  price: Price
  original_price: Price | null
  photos: Photo[]
  channel: Channel
  source_url: string
  published_at: string
  updated_at: string
}

export interface ProductDetail extends Product {
  source_text: string
}

export interface ProductPage {
  items: Product[]
  next_cursor: string | null
}
