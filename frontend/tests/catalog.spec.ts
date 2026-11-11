import { expect, test } from '@playwright/test'
import { channels, mockCatalog, products } from './fixtures'
import type { CatalogState } from './fixtures'

test('catalog paginates, deduplicates and handles missing media', async ({ page }, testInfo) => {
  const errors: string[] = []
  page.on('pageerror', (error) => errors.push(error.message))
  await mockCatalog(page)
  await page.goto('/')
  await expect(page.getByRole('article')).toHaveCount(2)
  await expect(page.getByText('72 €', { exact: true })).toBeVisible()
  await expect(page.getByText('4 999,50 ₽', { exact: true })).toBeVisible()
  await expect(page.getByText('Фото недоступно', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'Показать ещё' }).click()
  await expect(page.getByRole('article')).toHaveCount(3)
  await expect(page.getByText('3000', { exact: true })).toBeVisible()
  await expect(page.getByText('Цена из публикации', { exact: true })).toBeVisible()
  await expect(page.getByText('Фото появится позже', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Показать ещё' })).toHaveCount(0)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  expect(errors).toEqual([])
  await page.screenshot({ path: testInfo.outputPath('catalog.png'), fullPage: true })
})

test('normalized prices show all quoted currencies and their discounted amounts', async ({ page }) => {
  await mockCatalog(page, { products: [
    {
      ...products[1]!, title: 'PPFM',
      price: { kind: 'fixed', amount_minor: '650000', currency: 'RUB', raw: '65ОО Р' },
    },
    {
      ...products[0]!, title: 'Шуба',
      price: {
        kind: 'fixed', amount_minor: '504000', currency: 'RUB', raw: '5.600₽/200BYN',
        alternatives: [{ amount_minor: '18000', currency: 'BYN' }],
      },
      original_price: {
        kind: 'fixed', amount_minor: '560000', currency: 'RUB', raw: '5.600₽/200BYN',
        alternatives: [{ amount_minor: '20000', currency: 'BYN' }],
      },
    },
  ] })
  await page.goto('/')
  await expect(page.getByText('6 500 ₽', { exact: true })).toBeVisible()
  await expect(page.getByText('5 040 ₽ / 180 BYN', { exact: true })).toBeVisible()
  await expect(page.getByText('5 600 ₽ / 200 BYN', { exact: true })).toBeVisible()
  await expect(page.getByText('Цена из публикации', { exact: true })).toHaveCount(0)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  await page.getByRole('link', { name: 'Открыть: Шуба', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Карточка товара' })
  await expect(dialog.getByText('5 040 ₽ / 180 BYN', { exact: true })).toBeVisible()
  await expect(dialog.getByText('5 600 ₽ / 200 BYN', { exact: true })).toBeVisible()
  expect(await dialog.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true)
})

test('search, channel selection and reset request filtered data', async ({ page }) => {
  await mockCatalog(page)
  await page.goto('/')
  await page.getByRole('searchbox', { name: 'Поиск товаров' }).fill('рубашка')
  await expect(page.getByRole('article')).toHaveCount(1)
  await expect(page.getByRole('heading', { name: 'Рубашка из плотного хлопка' })).toBeVisible()
  await page.getByRole('combobox', { name: 'Канал' }).selectOption(channels[0]!.id)
  await expect(page.getByRole('heading', { name: 'Таких вещей пока не нашлось' })).toBeVisible()
  await page.getByRole('button', { name: 'Сбросить фильтры', exact: true }).click()
  await expect(page.getByRole('article')).toHaveCount(2)
  await expect(page.getByRole('searchbox')).toHaveValue('')
  await expect(page.getByRole('combobox')).toHaveValue('')
})

test('detail gallery and browser back preserve catalog filters and focus', async ({ page }, testInfo) => {
  await mockCatalog(page)
  await page.goto(`/?q=куртка&channel_id=${channels[0]!.id}`)
  const card = page.getByRole('link', { name: 'Открыть: Винтажная куртка' })
  await card.click()
  const dialog = page.getByRole('dialog', { name: 'Карточка товара' })
  await expect(dialog.getByRole('heading', { name: 'Винтажная куртка' })).toBeVisible()
  await expect(dialog.getByRole('link', { name: 'Открыть в Telegram' })).toHaveAttribute('href', products[0]!.source_url)
  await dialog.getByRole('button', { name: 'Следующее фото' }).click()
  await expect(dialog.getByText('2 / 2', { exact: true })).toBeVisible()
  await dialog.getByRole('button', { name: 'Показать фото 1' }).click()
  await expect(dialog.getByText('1 / 2', { exact: true })).toBeVisible()
  expect(await dialog.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true)
  await page.screenshot({ path: testInfo.outputPath('product.png') })
  await page.goBack()
  await expect(dialog).toHaveCount(0)
  await expect(page.getByRole('searchbox')).toHaveValue('куртка')
  await expect(page.getByRole('combobox')).toHaveValue(channels[0]!.id)
  await expect(card).toBeFocused()
})

test('empty catalog and a failed request have recoverable states', async ({ page }) => {
  const state: CatalogState = { failing: true }
  await mockCatalog(page, state)
  await page.goto('/')
  await expect(page.getByRole('heading', { name: 'Каталог пока не отвечает' })).toBeVisible()
  state.failing = false
  state.empty = true
  await page.getByRole('button', { name: 'Попробовать снова' }).click()
  await expect(page.getByRole('heading', { name: 'Здесь будут ваши новые находки' })).toBeVisible()
  state.empty = false
  await page.getByRole('button', { name: 'Обновить каталог' }).click()
  await expect(page.getByRole('article')).toHaveCount(2)
})

test('an open card refreshes and withdraws a deleted product', async ({ page }) => {
  const state: CatalogState = {}
  await mockCatalog(page, state)
  await page.clock.install()
  await page.goto(`/?product=${products[0]!.id}`)
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByRole('heading', { name: 'Винтажная куртка' })).toBeVisible()
  state.removed = true
  await page.clock.fastForward(15_000)
  await expect(dialog.getByRole('heading', { name: 'Эта вещь больше недоступна' })).toBeVisible()
  await expect(dialog.getByRole('link', { name: 'Открыть в Telegram' })).toHaveCount(0)
  await dialog.getByRole('button', { name: 'Вернуться в каталог' }).click()
  await expect(dialog).toHaveCount(0)
  await expect(page.getByRole('link', { name: 'Открыть: Винтажная куртка' })).toHaveCount(0)
})

test('a direct link closes without leaving the app and opens the channel', async ({ page }) => {
  await mockCatalog(page)
  await page.goto(`/?product=${products[0]!.id}`)
  const dialog = page.getByRole('dialog')
  await dialog.getByRole('button', { name: 'Все вещи этого канала' }).click()
  await expect(dialog).toHaveCount(0)
  await expect(page.getByRole('combobox')).toHaveValue(channels[0]!.id)
  await expect(page.getByRole('article')).toHaveCount(2)
  await page.getByRole('link', { name: 'Открыть: Винтажная куртка' }).click()
  await page.keyboard.press('Escape')
  await expect(dialog).toHaveCount(0)
  await expect(page.getByRole('combobox')).toHaveValue(channels[0]!.id)
})

test('Telegram theme, start parameter, BackButton and safe sharing work', async ({ page }) => {
  await mockCatalog(page)
  await page.route('https://telegram.org/js/telegram-web-app.js', (route) => route.fulfill({
    contentType: 'text/javascript',
    body: `
      window.__tg = { ready: 0, expanded: 0, backVisible: false, opened: '', copied: '', events: {} };
      window.Telegram = { WebApp: {
        initData: 'test-init-data', initDataUnsafe: { start_param: 'p_${products[0]!.id}' },
        colorScheme: 'dark', themeParams: {},
        ready() { window.__tg.ready++; }, expand() { window.__tg.expanded++; },
        openTelegramLink(url) { window.__tg.opened = url; },
        onEvent(name, callback) { window.__tg.events[name] = callback; }, offEvent() {},
        BackButton: {
          show() { window.__tg.backVisible = true; }, hide() { window.__tg.backVisible = false; },
          onClick(callback) { window.__tg.back = callback; }, offClick() {},
        },
      }};
      Object.defineProperty(navigator, 'clipboard', { value: {
        writeText: async (text) => { window.__tg.copied = text; },
      }});
    `,
  }))
  await page.goto('/?tgWebAppData=secret#tgWebAppData=secret-hash')
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByRole('heading', { name: 'Винтажная куртка' })).toBeVisible()
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark')
  expect(await page.evaluate('window.__tg.ready')).toBe(1)
  expect(await page.evaluate('window.__tg.expanded')).toBe(1)
  expect(await page.evaluate('window.__tg.backVisible')).toBe(true)
  await dialog.getByRole('link', { name: 'Открыть в Telegram' }).click()
  expect(await page.evaluate('window.__tg.opened')).toBe(products[0]!.source_url)
  await dialog.getByRole('button', { name: 'Скопировать ссылку' }).click()
  expect(await page.evaluate('window.__tg.copied')).toBe(`http://127.0.0.1:5173/?product=${products[0]!.id}`)
  await page.evaluate("window.Telegram.WebApp.colorScheme = 'light'; window.__tg.events.themeChanged()")
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'light')
  await page.evaluate('window.__tg.back()')
  await expect(dialog).toHaveCount(0)
  expect(await page.evaluate('window.__tg.backVisible')).toBe(false)
})
