"""Private worker panel for operators. It never opens the catalog DB."""

import re
from asyncio import gather, to_thread
from base64 import b64encode
from datetime import UTC, datetime
from hashlib import sha256
from html import escape
from os import getenv
from pathlib import Path
from time import time
from typing import Annotated
from uuid import UUID

from fastapi import FastAPI, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from worker.monitor_catalog import (
    CARD_ACTION_ROUTE,
    CARD_DETAIL_ROUTE,
    CARD_STYLES,
    DASHBOARD_CARDS,
    DEFAULT_CATALOG_ORIGIN,
    PHOTO_SCRIPT,
    local_catalog_origin,
    read_catalog_channels,
    read_catalog_detail,
    read_catalog_photo,
    read_catalog_preview,
    read_catalog_telegram,
    render_card_detail,
    render_channels,
    render_gallery,
)
from worker.monitoring import (
    DEFAULT_STATUS_PATH,
    EVENT_LIMIT,
    HEARTBEAT_SECONDS,
    Outcome,
    Phase,
    Snapshot,
    read_snapshot,
    status_path,
    worker_state,
)
from worker.schemas.catalog import (
    PREVIEW_LIMIT,
    PREVIEW_PHOTO_ROUTE,
    PreviewAction,
    PreviewChannelId,
    PreviewPhotoSize,
    PreviewStatus,
)
from worker.storefront_stats import REPORT_DAYS, StorefrontEvent, read_stats, stats_path
from worker.usage import (
    PROXYAPI_BALANCE_SECONDS,
    S3_SCAN_SECONDS,
    Probe,
    ProxyAPIBalance,
    S3Occupancy,
    UsagePeriod,
    utc_periods,
)

_TAILSCALE_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){2}ts\.net")
_STATES = {
    "offline": "Нет данных от воркера",
    "starting": "Запускается",
    "ready": "В работе",
    "degraded": "Проблема с подключением",
    "stopping": "Останавливается",
    "stopped": "Остановлен",
    "failed": "Завершился с ошибкой",
    "stale": "Свежего сигнала нет",
}
_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
# Poll just the status so an open dashboard doesn't reload JPEGs from S3 every heartbeat.
_WORKER_POLL = f"""
async function refreshWorker() {{
  const notice = document.getElementById("worker-poll-error");
  try {{
    if (document.hidden) return;
    const reply = await fetch("/worker-status", {{signal: AbortSignal.timeout(4000)}});
    if (reply.ok) {{
      const {{summary, rows}} = await reply.json();
      document.getElementById("worker-summary").innerHTML = summary;
      document.getElementById("worker-events").innerHTML = rows;
    }}
    notice.hidden = reply.ok;
  }} catch {{
    notice.hidden = false;
  }} finally {{
    setTimeout(refreshWorker, {HEARTBEAT_SECONDS * 1000});
  }}
}}
setTimeout(refreshWorker, {HEARTBEAT_SECONDS * 1000});
"""
_WORKER_POLL_HASH = b64encode(sha256(_WORKER_POLL.encode()).digest()).decode("ascii")
_PHOTO_SCRIPT_HASH = b64encode(sha256(PHOTO_SCRIPT.encode()).digest()).decode("ascii")
_PROBE_REASONS = {
    "access_denied": "нет разрешения",
    "invalid_response": "неожиданный ответ провайдера",
    "request_failed": "не удалось получить данные",
    "scan_limit": "превышен предел обхода бакета",
    "invalid_settings": "ошибка в настройках учёта",
}
_STOREFRONT_LABELS = {
    StorefrontEvent.CATALOG_OPEN: "Открытия каталога",
    StorefrontEvent.PRODUCT_OPEN: "Открытия карточек",
    StorefrontEvent.SELLER_CLICK: "«Написать продавцу»",
    StorefrontEvent.CHANNEL_CLICK: "«Посмотреть в канале»",
}


def _connection(connected: bool | None) -> str:
    if connected is None:
        return "—"
    return "подключён" if connected else "нет подключения"


def _timestamp(at: int) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%d.%m.%Y %H:%M:%S")


def _row(row: Outcome) -> str:
    reason = "; ".join(filter(None, (row["reason"], row["listing_reason"])))
    columns = (
        _timestamp(row["at"]),
        row["channel_id"],
        row["message_id"],
        row["source"],
        row["event"],
        row["outcome"],
        reason,
    )
    return (
        "<tr>"
        + "".join(f"<td>{escape(str(value or '—'))}</td>" for value in columns)
        + "</tr>"
    )


def _worker_fragments(snapshot: Snapshot | None) -> tuple[str, str]:
    state = worker_state(snapshot, time())
    updated = _timestamp(snapshot["updated_at"]) if snapshot else "—"
    telegram = _connection(snapshot["telegram"] if snapshot else None)
    rabbit = _connection(snapshot["rabbit"] if snapshot else None)
    summary = f"""<section class="status {state}" aria-label="Состояние воркера">
  <strong>{_STATES[state]}</strong>
  <p>Последний сигнал: {updated} · Время UTC · Обновление каждые {HEARTBEAT_SECONDS} с</p>
  <p>На момент сигнала: Telegram — {telegram}; RabbitMQ — {rabbit}.</p>
</section>"""
    rows = "".join(_row(row) for row in snapshot["events"]) if snapshot else ""
    return summary, rows or '<tr><td colspan="7">Событий пока нет.</td></tr>'


def _number(value: int) -> str:
    return f"{value:,}".replace(",", "\u202f")


def _size(value: int) -> str:
    if value < 1024:
        return f"{_number(value)} Б"
    power = (value.bit_length() - 1) // 10
    unit = ("Б", "КиБ", "МиБ", "ГиБ", "ТиБ", "ПиБ", "ЭиБ")[power]
    rounded = f"{value / 1024**power:.2f}".replace(".", ",")
    return f"{rounded} {unit} ({_number(value)} Б)"


def _rub(kopecks: int) -> str:
    rubles, fraction = divmod(abs(kopecks), 100)
    return f"{'−' if kopecks < 0 else ''}{_number(rubles)},{fraction:02d} ₽"


def _reported(tokens: int, reports: int, attempts: int) -> str:
    missing = attempts - reports
    if not missing:
        return _number(tokens)
    total = f"≥ {_number(tokens)}" if reports else "нет данных"
    return f"{total} ({_number(missing)} без отчёта)"


def _usage_rows(label: str, period: UsagePeriod | None) -> str:
    if period is None:
        return f'<tr><th scope="row">{label}</th><td colspan="4">Нет данных за период</td></tr>'
    rows = []
    for modality, tokens in (("Текст", period.text), ("Фото (vision)", period.vision)):
        incoming = _reported(tokens.input_tokens, tokens.input_reports, tokens.attempts)
        outgoing = _reported(
            tokens.output_tokens, tokens.output_reports, tokens.attempts
        )
        rows.append(
            f'<tr><th scope="row">{label}</th><td>{modality}</td><td>{_number(tokens.attempts)}</td>'
            f"<td>{incoming}</td><td>{outgoing}</td></tr>"
        )
    return "".join(rows)


def _probe_status(
    probe: Probe[S3Occupancy] | Probe[ProxyAPIBalance] | None,
    now: float,
    interval: int,
    running: bool,
) -> tuple[str, bool]:
    if probe is None:
        return "Недоступно: нет снимка", False
    if not probe.enabled:
        return "Недоступно: опрос выключен", False
    failure = probe.failure
    failed_at = (
        f"{_PROBE_REASONS[failure.reason]} ({_timestamp(failure.at)} UTC)"
        if failure is not None
        else None
    )
    if probe.updated_at is None:
        reason = failed_at or (
            "ожидается первая проверка" if running else "опрос остановлен"
        )
        return f"Недоступно: {reason}", False
    age = now - probe.updated_at
    stale = (
        not running
        or not -HEARTBEAT_SECONDS <= age < 2 * interval
        or failure is not None
    )
    label = "Устарело" if stale else "Актуально"
    status = f"{label} · Данные на {_timestamp(probe.updated_at)} UTC"
    if failed_at:
        status += f" · Последняя проверка: {failed_at}"
    return status, stale


def _usage_content(snapshot: Snapshot | None, now: float) -> str:
    usage = snapshot["usage"] if snapshot is not None else None
    running = worker_state(snapshot, now) in (
        Phase.STARTING,
        Phase.READY,
        Phase.DEGRADED,
    )
    day, month = utc_periods(int(now))
    periods = (
        (
            f"Сегодня ({datetime.fromtimestamp(day, UTC):%d.%m.%Y})",
            usage.local.day if usage else None,
            day,
        ),
        (
            f"Месяц ({datetime.fromtimestamp(month, UTC):%m.%Y})",
            usage.local.month if usage else None,
            month,
        ),
    )
    rows, uploads = [], []
    for label, saved, start in periods:
        period = saved if saved is not None and saved.starts_at == start else None
        rows.append(_usage_rows(label, period))
        uploaded = (
            f"{_number(period.uploads)} PUT · {_size(period.uploaded_bytes)}"
            if period is not None
            else "нет данных за период"
        )
        uploads.append(f"<li>{label}: {uploaded}</li>")
    local_status = "Нет данных от воркера"
    if usage is not None and snapshot is not None:
        status = (
            "Снимок счётчиков"
            if running
            else "Устарело: счётчики не обновляются. Последний снимок"
        )
        local_status = (
            f"{status}: {_timestamp(snapshot['updated_at'])} UTC"
            f" · Учёт с {_timestamp(usage.local.started_at)} UTC"
        )

    s3 = usage.s3 if usage else None
    storage = s3.value if s3 is not None else None
    s3_status, s3_stale = _probe_status(s3, now, S3_SCAN_SECONDS, running)
    used = _size(storage.size_bytes) if storage is not None else "нет данных"
    objects = _number(storage.objects) if storage is not None else "нет данных"
    limit = usage.s3_limit_bytes if usage else None
    limit_display = (
        _size(limit) if limit is not None else ("не задан" if usage else "нет данных")
    )
    remainder = "нет данных"
    if storage is not None and limit is not None:
        remainder = _size(max(0, limit - storage.size_bytes))
        if s3_stale:
            remainder += " (по устаревшему замеру)"

    proxyapi = usage.proxyapi if usage else None
    balance = proxyapi.value if proxyapi is not None else None
    proxy_status, _ = _probe_status(proxyapi, now, PROXYAPI_BALANCE_SECONDS, running)
    balance_details = "<p>Баланс аккаунта: нет данных.</p>"
    if balance is not None:
        if balance.budget is None:
            balance_details = f"<p>Баланс аккаунта: <strong>{_rub(balance.balance_kopecks)}</strong>.</p>"
        else:
            balance_details = (
                f"<p>Остаток бюджета ключа: <strong>{_rub(balance.balance_kopecks)}</strong>. "
                f"Лимит ключа: {_rub(balance.budget.limit_kopecks)}; "
                f"использовано: {_rub(balance.budget.used_kopecks)}.</p>"
                "<p>Баланс аккаунта недоступен с этим ключом.</p>"
            )

    return f"""<h1>Расходы и лимиты</h1>
<p><a href="#storefront-stats">Статистика витрины</a></p>
<p><strong>{local_status}</strong></p>
<section><h2>LLM · токены воркера</h2>
<p>Периоды календарные, по UTC. Учитываются завершившиеся попытки, включая повторы и ошибки.
Токены — из ответов провайдера. «≥» означает неполный учёт; стоимость в рублях по токенам не рассчитывается.</p>
<div class="table-scroll" tabindex="0" aria-label="Таблица токенов"><table>
<thead><tr><th scope="col">Период</th><th scope="col">Режим</th><th scope="col">Попыток</th>
<th scope="col">Входные токены</th><th scope="col">Выходные токены</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table></div></section>
<section><h2>S3 · объём бакета</h2>
<p><strong>{s3_status}</strong></p>
<ul><li>Занято текущими объектами: {used}</li><li>Число объектов: {objects}</li>
<li>Лимит оператора (справочный): {limit_display}</li><li>Расчётный остаток до лимита оператора: {remainder}</li></ul>
<p>Квота провайдера, общий трафик и число запросов: недоступны через стандартный S3 API.
Замер по списку объектов не включает старые версии и незавершённые загрузки.</p>
<h3>Загрузки воркера</h3><ul>{"".join(uploads)}</ul>
<p>Только успешные PUT этого воркера. Перезапись считается загрузкой, даже если число объектов не изменилось.</p>
</section>
<section><h2>Баланс ProxyAPI</h2>
<p><strong>{proxy_status}</strong></p>{balance_details}
</section>"""


def _storefront_stats_content(path: Path | None, now: float) -> str:
    title = '<section id="storefront-stats"><h2>Статистика витрины</h2>'
    if path is None:
        return title + "<p>Учёт не настроен.</p></section>"
    days = read_stats(path, datetime.fromtimestamp(now, UTC).date())
    if days is None:
        return title + "<p>Статистика пока недоступна.</p></section>"

    def row(label: str, counts: list[int]) -> str:
        values = "".join(f"<td>{_number(count)}</td>" for count in counts)
        return f'<tr><th scope="row">{label}</th>{values}</tr>'

    headings = "".join(
        f'<th scope="col">{label}</th>' for label in _STOREFRONT_LABELS.values()
    )
    totals = row(
        f"Последние {REPORT_DAYS} дней",
        [sum(day.counts[event] for day in days) for event in _STOREFRONT_LABELS],
    )
    daily = "".join(
        row(
            f"{'Сегодня · ' if index == 0 else ''}{day.day:%d.%m.%Y}",
            [day.counts[event] for event in _STOREFRONT_LABELS],
        )
        for index, day in enumerate(days)
    )
    return f"""{title}
<p>Итоги по дням UTC, включая сегодня. Прямые ссылки учитываются в открытиях карточек.
Это просмотры и клики, не уникальные люди, сообщения или покупки. До включения учёта данных нет.</p>
<div class="table-scroll" tabindex="0" aria-label="Действия на витрине"><table>
<thead><tr><th scope="col">Период</th>{headings}</tr></thead>
<tbody>{totals}{daily}</tbody></table></div></section>"""


def _page(
    title: str,
    content: str,
    *,
    refresh: bool = True,
    poll_worker: bool = False,
    image_origins: set[str] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    headers = _HEADERS.copy()
    scripts: dict[str, str] = {}
    if image_origins:
        headers["Content-Security-Policy"] += "; img-src " + " ".join(
            sorted(image_origins)
        )
        scripts[_PHOTO_SCRIPT_HASH] = PHOTO_SCRIPT
    if poll_worker:
        scripts[_WORKER_POLL_HASH] = _WORKER_POLL
        headers["Content-Security-Policy"] += "; connect-src 'self'"
    if scripts:
        headers["Content-Security-Policy"] += "; script-src " + " ".join(
            f"'sha256-{digest}'" for digest in scripts
        )
    script = "".join(f"<script>{source}</script>" for source in scripts.values())
    refresh_tag = (
        f'<meta http-equiv="refresh" content="{HEARTBEAT_SECONDS}">' if refresh else ""
    )
    return HTMLResponse(
        f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
{refresh_tag}
<title>{title}</title>
<style>
  :root {{ color-scheme: light dark; font-family: system-ui, sans-serif; }}
  main {{ max-width: 80rem; margin: 2rem auto; padding: 0 1rem; }}
  nav {{ display: flex; flex-wrap: wrap; gap: .5rem 1.5rem; }}
  .status {{ border-left: .35rem solid #7c879a; padding: .5rem 1rem; }}
  .ready {{ border-color: #218652; }}
  .stale, .degraded, .failed {{ border-color: #c46c16; }}
  .table-scroll {{ overflow: auto; }}
  table {{ border-collapse: collapse; width: 100%; font-size: .875rem; }}
  th, td {{ text-align: left; border-bottom: 1px solid #7c879a66; padding: .5rem; white-space: nowrap; }}
  td {{ font-family: ui-monospace, monospace; }}
{CARD_STYLES}
</style></head><body><main>
<nav aria-label="Панель воркера"><a href="/">Мониторинг</a><a href="/channels">Каналы</a><a href="/catalog">Карточки</a><a href="/usage">Расходы и лимиты</a></nav>
{content}</main>{script}</body></html>""",
        headers=headers,
        status_code=status_code,
    )


def create_app(
    path: Path,
    catalog_origin: str | None = None,
    *,
    tailscale_host: str | None = None,
    storefront_stats_path: Path | None = None,
) -> FastAPI:
    origin = local_catalog_origin(catalog_origin)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    # Serve preserves the browser's Host; allow exactly the configured device name.
    hosts = ["127.0.0.1", "localhost"]
    if host := (tailscale_host or "").strip().lower():
        if not _TAILSCALE_HOST.fullmatch(host):
            raise ValueError(
                "MONITOR_TAILSCALE_HOST must be a device hostname like node.tailnet.ts.net"
            )
        hosts.append(host)
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=hosts,
        www_redirect=False,
    )

    @app.get("/healthz", status_code=204)
    def health() -> Response:
        # The panel must stay available when the worker is offline.
        return Response(status_code=204, headers=_HEADERS)

    @app.get("/worker-status")
    def dashboard_worker_status() -> JSONResponse:
        summary, rows = _worker_fragments(read_snapshot(path))
        return JSONResponse({"summary": summary, "rows": rows}, headers=_HEADERS)

    @app.get("/", response_class=HTMLResponse)
    async def dashboard() -> HTMLResponse:
        snapshot, cards = await gather(
            to_thread(read_snapshot, path),
            read_catalog_preview(origin, DASHBOARD_CARDS, 0),
        )
        gallery, image_origins = render_gallery(cards, configured=origin is not None)
        summary, rows = _worker_fragments(snapshot)
        return _page(
            "Мониторинг воркера",
            f"""<h1>Мониторинг воркера</h1>
<div id="worker-summary">{summary}</div>
<p id="worker-poll-error" hidden>Не удалось обновить состояние воркера.</p>
{gallery}
<h2>Последние события (до {EVENT_LIMIT})</h2>
<div class="table-scroll" tabindex="0" aria-label="Таблица событий воркера"><table>
<thead><tr><th scope="col">Время UTC</th><th scope="col">Канал</th><th scope="col">Сообщение</th>
<th scope="col">Источник</th><th scope="col">Событие</th><th scope="col">Итог</th><th scope="col">Причина</th></tr></thead>
<tbody id="worker-events">{rows}</tbody>
</table></div>""",
            refresh=False,
            poll_worker=True,
            image_origins=image_origins,
        )

    @app.get("/catalog", response_class=HTMLResponse)
    async def dashboard_catalog(
        offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
        status: PreviewStatus = "active",
        channel_id: PreviewChannelId | None = None,
    ) -> HTMLResponse:
        cards = await read_catalog_preview(
            origin, PREVIEW_LIMIT, offset, status=status, channel_id=channel_id
        )
        gallery, image_origins = render_gallery(
            cards,
            configured=origin is not None,
            full=True,
            offset=offset,
            status=status,
            channel_id=channel_id,
        )
        return _page(
            "Карточки",
            f"<h1>Карточки</h1>{gallery}",
            refresh=False,
            image_origins=image_origins,
        )

    @app.get("/channels", response_class=HTMLResponse)
    async def dashboard_channels() -> HTMLResponse:
        channels = await read_catalog_channels(origin)
        return _page(
            "Каналы",
            render_channels(channels, configured=origin is not None),
            refresh=False,
        )

    @app.get("/usage", response_class=HTMLResponse)
    def dashboard_usage() -> HTMLResponse:
        now = time()
        return _page(
            "Расходы и лимиты",
            _usage_content(read_snapshot(path), now)
            + _storefront_stats_content(storefront_stats_path, now),
        )

    @app.get(CARD_DETAIL_ROUTE, response_class=HTMLResponse)
    async def dashboard_card(
        post_id: UUID, channel_id: PreviewChannelId | None = None
    ) -> HTMLResponse:
        detail, status = await read_catalog_detail(origin, post_id)
        if detail is None:
            notice = (
                "Карточка больше недоступна."
                if status == 404
                else "Не удалось загрузить карточку. Попробуй обновить страницу."
            )
            return _page(
                "Карточка недоступна",
                f'<h1>{notice}</h1><p><a href="/catalog">К карточкам</a></p>',
                refresh=False,
                status_code=status,
            )
        content, image_origins = render_card_detail(detail, channel_id=channel_id)
        return _page(
            "Карточка товара", content, refresh=False, image_origins=image_origins
        )

    @app.get(CARD_ACTION_ROUTE)
    async def dashboard_telegram(post_id: UUID, action: PreviewAction) -> Response:
        target = await read_catalog_telegram(origin, post_id, action)
        if target is None:
            return _page(
                "Переход недоступен",
                '<h1>Ссылка в Telegram сейчас недоступна.</h1><p><a href="/catalog">К карточкам</a></p>',
                refresh=False,
                status_code=404,
            )
        return RedirectResponse(target, status_code=303, headers=_HEADERS)

    @app.get(PREVIEW_PHOTO_ROUTE)
    async def dashboard_photo(
        request: Request, size: PreviewPhotoSize = "original"
    ) -> Response:
        image = await read_catalog_photo(origin, request.url.path, size=size)
        if image is None:
            return Response(status_code=404, headers=_HEADERS)
        return Response(image, media_type="image/jpeg", headers=_HEADERS)

    return app


app = create_app(
    status_path() or DEFAULT_STATUS_PATH,
    getenv("MONITOR_CATALOG_ORIGIN", DEFAULT_CATALOG_ORIGIN),
    tailscale_host=getenv("MONITOR_TAILSCALE_HOST"),
    storefront_stats_path=stats_path(),
)
