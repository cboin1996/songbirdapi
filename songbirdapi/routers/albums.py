from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from .. import albums, crud
from ..database import get_db
from ..dependencies import get_current_user
from ..models import User
from .songs import AlbumSummary

router = APIRouter(prefix="/albums", tags=["albums"])


class AlbumSearchResponse(BaseModel):
    items: list[AlbumSummary]
    has_more: bool


@router.get("", response_model=AlbumSearchResponse)
async def search_albums(
    q: str = Query("", max_length=200),
    limit: int = Query(10, ge=1, le=50),
    offset: int = Query(0, ge=0, le=10_000),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Albums the caller can see (a public song, or a song in their library)."""
    rows, has_more = await albums.search_visible(db, current_user.id, q, limit, offset)
    return AlbumSearchResponse(
        items=[AlbumSummary(**crud.album_summary(a)) for a in rows],
        has_more=has_more,
    )
