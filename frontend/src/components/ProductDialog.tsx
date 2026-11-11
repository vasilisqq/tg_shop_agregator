import { useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { closeProduct, shareProductUrl, showChannel } from '../hooks/useCatalogLocation'
import { useOnline } from '../hooks/useOnline'
import { ApiError, getProduct } from '../lib/api'
import { formatDate } from '../lib/format'
import { telegramApp } from '../lib/telegram'
import { Gallery } from './Gallery'
import { Icon } from './Icon'
import { ProductPrice } from './ProductPrice'
import { StatePanel } from './StatePanel'

export function ProductDialog({ productId }: { productId: string }) {
  const dialog = useRef<HTMLDialogElement>(null)
  const queryClient = useQueryClient()
  const online = useOnline()
  const [copied, setCopied] = useState(false)
  const [showCopyField, setShowCopyField] = useState(false)
  const query = useQuery({
    queryKey: ['product', productId],
    queryFn: ({ signal }) => getProduct(productId, signal),
    staleTime: 0,
    refetchOnWindowFocus: 'always',
    refetchInterval: (state) => state.state.error instanceof ApiError &&
      state.state.error.status === 404 ? false : 15_000,
  })
  const unavailable = query.error instanceof ApiError && query.error.status === 404
  const product = query.data

  useEffect(() => {
    const element = dialog.current
    if (!element) return
    const previousFocus = document.activeElement
    const overflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    element.showModal()
    const back = telegramApp()?.BackButton
    back?.show()
    back?.onClick(closeProduct)
    return () => {
      back?.offClick(closeProduct)
      back?.hide()
      element.close()
      document.body.style.overflow = overflow
      if (previousFocus instanceof HTMLElement && previousFocus.isConnected) {
        previousFocus.focus({ preventScroll: true })
      }
    }
  }, [])

  useEffect(() => {
    if (unavailable) void queryClient.invalidateQueries({ queryKey: ['products'] })
  }, [unavailable, queryClient])

  async function copyLink() {
    try {
      await navigator.clipboard.writeText(shareProductUrl(productId))
      setCopied(true)
      setShowCopyField(false)
    } catch {
      setShowCopyField(true)
    }
  }

  return <dialog ref={dialog} className="product-dialog" aria-label="Карточка товара"
    onCancel={(event) => { event.preventDefault(); closeProduct() }}
    onClick={(event) => { if (event.target === event.currentTarget) closeProduct() }}>
    <div className="product-dialog__content">
      <header className="product-dialog__header">
        <span className="eyebrow">Находка в деталях</span>
        <div className="product-dialog__tools">
          <button className="icon-button" aria-label={copied ? 'Ссылка скопирована' : 'Скопировать ссылку'}
            onClick={() => void copyLink()}><Icon name={copied ? 'check' : 'link'} /></button>
          <button className="icon-button" aria-label="Закрыть карточку" onClick={closeProduct} autoFocus>
            <Icon name="close" />
          </button>
        </div>
      </header>

      {copied && <p className="copy-notice" role="status">Ссылка скопирована</p>}
      {showCopyField && <label className="copy-field">Ссылка на товар
        <input readOnly value={shareProductUrl(productId)} onFocus={(event) => event.target.select()} />
      </label>}
      {!online && <p className="inline-notice" role="status">
        <Icon name="wifi" />Нет сети. Карточка обновится после подключения.
      </p>}

      {unavailable ? <StatePanel title="Эта вещь больше недоступна"
        description="Публикация удалена или больше не отображается в каталоге. Посмотрите другие находки."
        action={{ label: 'Вернуться в каталог', onClick: closeProduct }} />
        : !product && query.isError ? <StatePanel kind="error" title="Не удалось открыть вещь"
          description={query.error.message}
          action={{ label: 'Попробовать снова', onClick: () => void query.refetch() }} />
          : !product ? <div className="detail-skeleton" role="status" aria-label="Загружаем карточку">
            <div className="skeleton skeleton--image" />
            <div><div className="skeleton skeleton--title" /><div className="skeleton skeleton--price" /></div>
          </div>
            : <>
              {query.isError && <div className="inline-notice" role="alert">
                Не удалось обновить карточку.
                <button className="text-button" onClick={() => void query.refetch()}>Повторить</button>
              </div>}
              <div className="product-dialog__layout">
                <Gallery product={product} />
                <div className="product-detail">
                  <button className="channel-link" onClick={() => showChannel(product.channel.id)}>
                    <span className="channel-avatar">{product.channel.title.slice(0, 1).toUpperCase()}</span>
                    <span>{product.channel.title}</span>
                    <Icon name="chevron" width="15" height="15" />
                  </button>
                  <h2>{product.title}</h2>
                  {product.size && <span className="size-tag">Размер {product.size}</span>}
                  <ProductPrice product={product} />
                  {product.original_price && <p className="price-note">Цена снижена в канале</p>}

                  <a className="button button--primary source-button" href={product.source_url}
                    target="_blank" rel="noopener noreferrer" onClick={(event) => {
                      const app = telegramApp()
                      if (app && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
                        event.preventDefault()
                        app.openTelegramLink(product.source_url)
                      }
                    }}>
                    <Icon name="telegram" />Открыть в Telegram<Icon name="external" width="18" height="18" />
                  </a>
                  <p className="source-caption">Оригинальная публикация и контакт продавца</p>

                  {product.description && <section className="product-description">
                    <h3>Об этой вещи</h3>
                    <p>{product.description}</p>
                  </section>}

                  <dl className="product-dates">
                    <div><dt>Опубликовано</dt><dd><time dateTime={product.published_at}>
                      {formatDate(product.published_at, true)}
                    </time></dd></div>
                    <div><dt>Обновлено</dt><dd><time dateTime={product.updated_at}>
                      {formatDate(product.updated_at, true)}
                    </time></dd></div>
                  </dl>
                  {product.source_text && <details className="source-text">
                    <summary>Текст публикации<Icon name="down" width="17" height="17" /></summary>
                    <p>{product.source_text}</p>
                  </details>}
                  <button className="all-channel-products" onClick={() => showChannel(product.channel.id)}>
                    Все вещи этого канала<Icon name="arrow" width="18" height="18" />
                  </button>
                </div>
              </div>
            </>}
    </div>
  </dialog>
}
