import type { Product } from '../types'
import { openProduct, productUrl } from '../hooks/useCatalogLocation'
import { discountPercent, formatDate } from '../lib/format'
import { Icon } from './Icon'
import { ProductImage } from './ProductImage'
import { ProductPrice } from './ProductPrice'

export function ProductCard({ product, eager }: { product: Product; eager: boolean }) {
  const discount = discountPercent(product.price, product.original_price)
  const cover = product.photos.find((photo) => photo.url)?.url || null

  return <article className="product-card">
    <a className="product-card__link" href={productUrl(product.id)}
      aria-label={`Открыть: ${product.title}`}
      onClick={(event) => {
        if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return
        event.preventDefault()
        openProduct(product.id)
      }}>
      <div className="product-card__image">
        <ProductImage url={cover} alt={product.title} eager={eager} />
        {discount !== null && <span className="discount-badge">−{discount}%</span>}
        {product.photos.length > 1 && <span className="photo-count">
          <Icon name="photos" width="14" height="14" />
          <span>{product.photos.length}<span className="sr-only"> фото</span></span>
        </span>}
        <span className="product-card__open"><Icon name="external" /></span>
      </div>
      <div className="product-card__info">
        <ProductPrice product={product} />
        <h3>{product.title}</h3>
        {product.size && <p className="product-card__size">Размер {product.size}</p>}
        <div className="product-card__source">
          <span className="source-name">{product.channel.title}</span>
          <span aria-hidden="true">·</span>
          <time dateTime={product.published_at}>{formatDate(product.published_at)}</time>
        </div>
      </div>
    </a>
  </article>
}
