import { useState } from 'react'
import { Icon } from './Icon'

interface Props {
  url: string | null
  alt: string
  eager?: boolean
}

export function ProductImage({ url, alt, eager = false }: Props) {
  const [failed, setFailed] = useState<string | null>(null)
  if (!url || failed === url) {
    return <div className="image-placeholder" role="img" aria-label={alt}>
      <Icon name="shirt" width="44" height="44" />
      <span>{url ? 'Фото недоступно' : 'Фото появится позже'}</span>
    </div>
  }
  return <img src={url} alt={alt} loading={eager ? 'eager' : 'lazy'} decoding="async"
    onError={() => setFailed(url)} />
}
