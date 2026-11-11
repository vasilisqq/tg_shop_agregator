import { useRef, useState } from 'react'
import type { Product } from '../types'
import { Icon } from './Icon'
import { ProductImage } from './ProductImage'

export function Gallery({ product }: { product: Product }) {
  const track = useRef<HTMLDivElement>(null)
  const [active, setActive] = useState(0)
  const photos = product.photos
  const index = Math.min(active, Math.max(photos.length - 1, 0))

  function move(next: number) {
    const element = track.current
    if (!element) return
    element.scrollTo({
      left: next * element.clientWidth,
      behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth',
    })
  }

  return <section className="gallery" aria-label="Фотографии товара">
    <div className="gallery__main">
      <div className="gallery__track" ref={track} onScroll={(event) => {
        const element = event.currentTarget
        if (element.clientWidth) setActive(Math.round(element.scrollLeft / element.clientWidth))
      }}>
        {photos.length ? photos.map((photo, photoIndex) => <div className="gallery__slide"
          key={`${photo.message_id}-${photo.photo_id}`} role="group"
          aria-label={`Фото ${photoIndex + 1} из ${photos.length}`}>
          <ProductImage url={photo.url} alt={`${product.title} — фото ${photoIndex + 1}`}
            eager={photoIndex === 0} />
        </div>) : <div className="gallery__slide">
          <ProductImage url={null} alt={product.title} />
        </div>}
      </div>
      {photos.length > 1 && <>
        <span className="gallery__counter" aria-live="polite">{index + 1} / {photos.length}</span>
        <button className="icon-button gallery__arrow gallery__arrow--previous"
          aria-label="Предыдущее фото" onClick={() => move(index - 1)} disabled={index === 0}>
          <Icon name="chevron" />
        </button>
        <button className="icon-button gallery__arrow gallery__arrow--next"
          aria-label="Следующее фото" onClick={() => move(index + 1)} disabled={index === photos.length - 1}>
          <Icon name="chevron" />
        </button>
      </>}
    </div>
    {photos.length > 1 && <div className="gallery__thumbnails" aria-label="Выбрать фотографию">
      {photos.map((photo, photoIndex) => <button key={`${photo.message_id}-${photo.photo_id}`}
        className="gallery__thumbnail" aria-label={`Показать фото ${photoIndex + 1}`}
        aria-pressed={index === photoIndex} onClick={() => move(photoIndex)}>
        <ProductImage url={photo.url} alt="" />
      </button>)}
    </div>}
  </section>
}
