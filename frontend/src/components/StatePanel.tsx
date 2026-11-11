import { Icon } from './Icon'

interface Props {
  kind?: 'empty' | 'error' | 'search'
  title: string
  description: string
  action?: { label: string; onClick: () => void }
}

export function StatePanel({ kind = 'empty', title, description, action }: Props) {
  return <div className="state-panel" role={kind === 'error' ? 'alert' : 'status'}>
    <div className="state-panel__icon">
      <Icon name={kind === 'error' ? 'refresh' : kind === 'search' ? 'search' : 'shirt'}
        width="32" height="32" />
    </div>
    <h3>{title}</h3>
    <p>{description}</p>
    {action && <button className="button button--secondary" onClick={action.onClick}>
      {action.label}<Icon name="arrow" width="17" height="17" />
    </button>}
  </div>
}

export function CatalogSkeleton() {
  return <div className="product-grid" role="status" aria-label="Загружаем товары">
    {Array.from({ length: 8 }, (_, index) => <div className="product-skeleton" key={index} aria-hidden="true">
      <div className="skeleton skeleton--image" />
      <div className="skeleton skeleton--price" />
      <div className="skeleton skeleton--title" />
      <div className="skeleton skeleton--meta" />
    </div>)}
  </div>
}
