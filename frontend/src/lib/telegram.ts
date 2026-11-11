interface TelegramWebApp {
  initData: string
  initDataUnsafe?: { start_param?: string }
  colorScheme: 'light' | 'dark'
  themeParams: { bg_color?: string; secondary_bg_color?: string }
  ready(): void
  expand(): void
  setHeaderColor?(color: string): void
  setBackgroundColor?(color: string): void
  openTelegramLink(url: string): void
  onEvent(event: string, callback: () => void): void
  offEvent(event: string, callback: () => void): void
  BackButton?: {
    show(): void
    hide(): void
    onClick(callback: () => void): void
    offClick(callback: () => void): void
  }
}

declare global {
  interface Window {
    Telegram?: { WebApp?: TelegramWebApp }
  }
}

export function telegramApp(): TelegramWebApp | undefined {
  const app = window.Telegram?.WebApp
  return app?.initData ? app : undefined
}

export function initializeTelegram(): void {
  const app = telegramApp()
  const systemTheme = window.matchMedia('(prefers-color-scheme: dark)')
  const applyTheme = () => {
    const dark = app ? app.colorScheme === 'dark' : systemTheme.matches
    document.documentElement.dataset.theme = dark ? 'dark' : 'light'
    const background = app?.themeParams.secondary_bg_color || (dark ? '#171b17' : '#f5f6f1')
    document.querySelector('meta[name="theme-color"]')?.setAttribute('content', background)
    app?.setHeaderColor?.('secondary_bg_color')
    app?.setBackgroundColor?.(background)
  }
  applyTheme()
  systemTheme.addEventListener('change', applyTheme)
  app?.onEvent('themeChanged', applyTheme)
  app?.ready()
  app?.expand()

  const startParam = app?.initDataUnsafe?.start_param
  if (startParam?.startsWith('p_') && !new URLSearchParams(location.search).has('product')) {
    const id = startParam.slice(2)
    if (/^[\da-f]{8}-[\da-f]{4}-[\da-f]{4}-[\da-f]{4}-[\da-f]{12}$/i.test(id)) {
      const url = new URL(location.href)
      url.searchParams.set('product', id)
      history.replaceState(history.state, '', url)
    }
  }
}
