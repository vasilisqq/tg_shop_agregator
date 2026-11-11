import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { setFilters, useCatalogLocation } from './hooks/useCatalogLocation'
import { useDebounced } from './hooks/useDebounced'
import { useOnline } from './hooks/useOnline'
import { getChannels, getProducts } from './lib/api'
import { productCount } from './lib/format'
import { Icon } from './components/Icon'
import { ProductCard } from './components/ProductCard'
import { ProductDialog } from './components/ProductDialog'
import { CatalogSkeleton, StatePanel } from './components/StatePanel'

export function App() {
  const { q, channelId, productId } = useCatalogLocation()
  const search = useDebounced(q.trim())
  const online = useOnline()
  const channels = useQuery({
    queryKey: ['channels'],
    queryFn: ({ signal }) => getChannels(signal),
    staleTime: 60_000,
  })
  const products = useInfiniteQuery({
    queryKey: ['products', search, channelId],
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) => getProducts(search, channelId, pageParam, signal),
    getNextPageParam: (lastPage) => lastPage.next_cursor ?? undefined,
  })
  // Правки между страницами не должны создавать повторные карточки.
  const items = [...new Map(products.data?.pages.flatMap((page) =>
    page.items.map((product) => [product.id, product] as const))).values()]
  const hasFilters = Boolean(q.trim() || channelId)
  const channelOptions = channels.data || []
  const selectedChannel = channelOptions.find((channel) => channel.id === channelId)
  const searching = q.trim() !== search
  const reset = () => setFilters('', '')

  return <>
    <a className="skip-link" href="#catalog">Перейти к товарам</a>
    <div className="app-shell">
      <header className="site-header">
        <a href="/" className="brand" aria-label="TG Market — каталог" onClick={(event) => {
          if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return
          event.preventDefault()
          reset()
          window.scrollTo({ top: 0 })
        }}>
          <span className="brand__mark"><Icon name="spark" width="28" height="28" /></span>
          <span>tg<span className="brand__light">market</span><span className="brand__dot">.</span></span>
        </a>
        <a className="header-catalog" href="#catalog"><span />Каталог</a>
        <span className="header-note"><Icon name="telegram" width="17" height="17" />Находки из Telegram</span>
      </header>

      <main>
        <section className="hero" aria-labelledby="hero-title">
          <div className="hero__copy">
            <p className="eyebrow"><span className="status-dot" />Вещи с историей</p>
            <h1 id="hero-title">Хорошие вещи.<br /><span>Новая история.</span></h1>
            <p className="hero__description">Одежда из любимых Telegram-каналов.<br className="desktop-break" />
              {' '}Находите своё — всё уже в одном каталоге.</p>
          </div>
          <div className="hero__aside">
            <div className="discovery-stamp" aria-hidden="true">
              <Icon name="spark" width="39" height="39" />
              <span>Вторые руки.<br />Первый выбор.</span>
            </div>
            <a className="hero__link" href="#catalog">За новой находкой<Icon name="arrow" width="19" height="19" /></a>
          </div>
        </section>

        {!online && <p className="offline-notice" role="status">
          <Icon name="wifi" />Нет сети. Каталог обновится после подключения.
        </p>}

        <section className="catalog" id="catalog" aria-labelledby="catalog-title">
          <div className="catalog__heading">
            <div className="catalog__title-group">
              <h2 id="catalog-title">{hasFilters ? 'Ваши находки' : 'Свежие находки'}</h2>
              <span className="catalog__count" aria-live="polite">
                {products.data && !searching
                  ? `${productCount(items.length)}${products.hasNextPage ? '+' : ''}`
                  : products.isError ? 'Нет данных' : 'Загружаем…'}
              </span>
            </div>
            <button className="refresh-button" aria-label="Обновить каталог" title="Обновить каталог"
              disabled={products.isFetching || !online} onClick={() => void products.refetch()}>
              <Icon name="refresh" className={products.isFetching ? 'is-spinning' : ''} />
              <span>Обновить</span>
            </button>
          </div>

          <div className="catalog__filters" role="search" aria-label="Поиск по каталогу">
            <div className="search-field">
              <Icon name="search" width="21" height="21" />
              <input type="search" aria-label="Поиск товаров" placeholder="Что хочется найти?"
                value={q} maxLength={200} onChange={(event) => setFilters(event.target.value, channelId)}
                autoComplete="off" enterKeyHint="search" />
              {q && <button className="icon-button search-field__clear" aria-label="Очистить поиск"
                onClick={() => setFilters('', channelId)}><Icon name="close" width="17" height="17" /></button>}
            </div>
            <div className="channel-select">
              <Icon name="telegram" width="18" height="18" />
              <select aria-label="Канал" value={channelId} disabled={channels.isPending && !channels.data}
                onChange={(event) => setFilters(q, event.target.value)}>
                <option value="">{channels.isPending ? 'Загрузка каналов…' : 'Все каналы'}</option>
                {channelId && !selectedChannel && <option value={channelId}>Выбранный канал</option>}
                {channelOptions.map((channel) => <option key={channel.id} value={channel.id}>
                  {channel.title}
                </option>)}
              </select>
              <Icon name="down" width="16" height="16" />
            </div>
          </div>

          {channels.isError && <div className="inline-notice" role="alert">
            Не удалось загрузить каналы.
            <button className="text-button" onClick={() => void channels.refetch()}>Повторить</button>
          </div>}

          <div className="catalog__subline">
            <span>{selectedChannel ? selectedChannel.title : 'Маленькие открытия для вашего гардероба'}</span>
            <div>
              {hasFilters && <button className="text-button reset-filters" onClick={reset}>
                Сбросить<Icon name="close" width="14" height="14" />
              </button>}
              <span className="sort-label"><Icon name="sort" width="17" height="17" />Сначала новые</span>
            </div>
          </div>

          <div aria-busy={products.isPending || searching}>
            {products.isPending ? <CatalogSkeleton />
              : products.isError && !items.length ? <StatePanel kind="error" title="Каталог пока не отвечает"
                description={products.error.message}
                action={{ label: 'Попробовать снова', onClick: () => void products.refetch() }} />
                : !items.length ? <StatePanel kind={hasFilters ? 'search' : 'empty'}
                  title={hasFilters ? 'Таких вещей пока не нашлось' : 'Здесь будут ваши новые находки'}
                  description={hasFilters
                    ? 'Попробуйте другой запрос или посмотрите вещи из всех каналов.'
                    : 'Товары появятся после синхронизации подключённых Telegram-каналов. Загляните чуть позже.'}
                  action={hasFilters ? { label: 'Сбросить фильтры', onClick: reset } : undefined} />
                  : <div className={`product-grid ${searching ? 'product-grid--updating' : ''}`}>
                    {items.map((product, index) => <ProductCard key={product.id} product={product} eager={index < 4} />)}
                  </div>}
          </div>

          {products.isError && items.length > 0 && <div className="inline-notice catalog__load-error" role="alert">
            {products.isFetchNextPageError ? 'Не удалось загрузить следующие вещи.' : 'Не удалось обновить каталог.'}
            <button className="text-button" onClick={() => {
              if (products.isFetchNextPageError) void products.fetchNextPage()
              else void products.refetch()
            }}>Повторить</button>
          </div>}
          {products.hasNextPage && <div className="load-more">
            <button className="button button--secondary" disabled={products.isFetching || !online}
              onClick={() => void products.fetchNextPage()}>
              {products.isFetchingNextPage ? 'Загружаем находки…' : 'Показать ещё'}
              <Icon name={products.isFetchingNextPage ? 'refresh' : 'down'}
                className={products.isFetchingNextPage ? 'is-spinning' : ''} width="18" height="18" />
            </button>
          </div>}
          {items.length > 0 && !products.hasNextPage && <p className="catalog__end">
            <Icon name="spark" width="15" height="15" />Пока это все находки. Продолжение следует.
          </p>}
        </section>
      </main>

      <footer className="site-footer">
        <span>Меньше нового. Больше своего.</span>
        <span>tgmarket<span className="brand__dot">.</span></span>
      </footer>
    </div>
    {productId && <ProductDialog key={productId} productId={productId} />}
  </>
}
