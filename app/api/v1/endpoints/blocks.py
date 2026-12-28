from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_async
from app.dependencies import get_current_user
from app.models.user import User
from app.services.block_service import BlockService

router = APIRouter(tags=["blocks"])


class BlockItem(BaseModel):
    user_id: int
    created_at: datetime


@router.get("", response_model=list[BlockItem])
async def list_blocks(current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db_async)):
    return await BlockService(db).list_own(current_user.id)


@router.post("/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def create_block(user_id: int, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db_async)):
    try:
        await BlockService(db).create(current_user.id, user_id)
    except ValueError:
        raise HTTPException(400, detail={"code": "SELF_BLOCK"})
    except LookupError:
        raise HTTPException(404, detail={"code": "USER_NOT_FOUND"})
    return Response(status_code=204)


@router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_block(user_id: int, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db_async)):
    try:
        await BlockService(db).remove(current_user.id, user_id)
    except ValueError:
        raise HTTPException(400, detail={"code": "SELF_BLOCK"})
    return Response(status_code=204)