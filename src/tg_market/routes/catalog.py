from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from tg_market.schemas.catalog import CatalogChannel, CatalogPage, CatalogProductDetail
from tg_market.services.catalog import CatalogService

router = APIRouter(prefix="/api/v1", tags=["Каталог"])


def get_catalog(request: Request, response: Response) -> CatalogService:
    # Цена и доступность пересчитываются при чтении, в том числе после истечения акции.
    response.headers["Cache-Control"] = "no-store"
    return CatalogService(request.app.state.database)


@router.get("/channels")
async def list_channels(
    catalog: Annotated[CatalogService, Depends(get_catalog)],
) -> list[CatalogChannel]:
    return await catalog.list_channels()


@router.get("/products")
async def list_products(
    catalog: Annotated[CatalogService, Depends(get_catalog)],
    q: Annotated[str, Query(max_length=200)] = "",
    channel_id: Annotated[int | None, Query(ge=-(2**63), le=2**63 - 1)] = None,
    cursor: Annotated[str | None, Query(max_length=1024)] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 24,
) -> CatalogPage:
    try:
        return await catalog.list_products(q=q, channel_id=channel_id, cursor=cursor, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/products/{product_id}")
async def get_product(
    product_id: UUID, catalog: Annotated[CatalogService, Depends(get_catalog)],
) -> CatalogProductDetail:
    product = await catalog.get_product(product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="Товар больше недоступен.")
    return product
