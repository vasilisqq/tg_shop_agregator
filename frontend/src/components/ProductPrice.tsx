import type { Product } from '../types'
import { formatPrice } from '../lib/format'

export function ProductPrice({ product }: { product: Product }) {
  const quote = product.price.kind === 'unknown' ? product.price.raw?.trim() : null

  return <div className={`product-price ${product.price.kind === 'fixed' ? '' : 'product-price--unknown'}`}>
    <span className={quote ? 'product-price__quote' : undefined} title={quote || undefined}>
      {formatPrice(product.price)}
    </span>
    {quote && <span className="product-price__caption">Цена из публикации</span>}
    {product.original_price && <span className="product-price__previous">
      <span className="sr-only">Прежняя цена: </span>
      <s>{formatPrice(product.original_price)}</s>
    </span>}
  </div>
}
