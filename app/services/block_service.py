"""Directed blocks and the shared chat write barrier. Never cache block decisions."""

from sqlalchemy import and_, delete, or_, select

from app.models.user import User
from app.models.provider import Provider
from app.models.user_block import UserBlock


class ChatUnavailable(Exception):
    """A chat operation is unavailable, without revealing who blocked whom."""


class BlockService:
    def __init__(self, db):
        self.db = db

    async def lock_users(self, first_id, second_id):
        # All chat writes and block mutations take the same row locks, in ID order.
        # PostgreSQL READ COMMITTED: the subsequent block query sees committed changes.
        result = await self.db.execute(
            select(User.id).where(User.id.in_({first_id, second_id}))
            .order_by(User.id).with_for_update()
        )
        return set(result.scalars().all())

    async def is_blocked(self, first_id, second_id):
        result = await self.db.execute(
            select(UserBlock.id).where(or_(
                and_(UserBlock.blocker_id == first_id, UserBlock.blocked_id == second_id),
                and_(UserBlock.blocker_id == second_id, UserBlock.blocked_id == first_id),
            )).limit(1)
        )
        return result.scalar_one_or_none() is not None

    async def require_available(self, first_id, second_id, *, lock=False):
        if first_id == second_id:
            raise ChatUnavailable()
        if lock and await self.lock_users(first_id, second_id) != {first_id, second_id}:
            raise ChatUnavailable()
        if await self.is_blocked(first_id, second_id):
            raise ChatUnavailable()

    async def conversation_participants(self, conversation, user_id, *, lock=False):
        provider_id = (await self.db.execute(
            select(Provider.user_id).where(Provider.id == conversation.provider_id)
        )).scalar_one_or_none()
        if provider_id is None or user_id not in (conversation.client_id, provider_id):
            raise ChatUnavailable()
        await self.require_available(conversation.client_id, provider_id, lock=lock)
        return conversation.client_id, provider_id

    async def create(self, blocker_id, blocked_id):
        if blocker_id == blocked_id:
            raise ValueError("SELF_BLOCK")
        if await self.lock_users(blocker_id, blocked_id) != {blocker_id, blocked_id}:
            raise LookupError("USER_NOT_FOUND")
        exists = (await self.db.execute(select(UserBlock.id).where(
            UserBlock.blocker_id == blocker_id, UserBlock.blocked_id == blocked_id
        ))).scalar_one_or_none()
        if exists is None:
            self.db.add(UserBlock(blocker_id=blocker_id, blocked_id=blocked_id))
        await self.db.commit()

    async def remove(self, blocker_id, blocked_id):
        if blocker_id == blocked_id:
            raise ValueError("SELF_BLOCK")
        await self.lock_users(blocker_id, blocked_id)
        await self.db.execute(delete(UserBlock).where(
            UserBlock.blocker_id == blocker_id, UserBlock.blocked_id == blocked_id
        ))
        await self.db.commit()

    async def list_own(self, blocker_id):
        result = await self.db.execute(select(UserBlock.blocked_id, UserBlock.created_at)
            .where(UserBlock.blocker_id == blocker_id)
            .order_by(UserBlock.created_at.desc(), UserBlock.blocked_id))
        return [{"user_id": row.blocked_id, "created_at": row.created_at} for row in result]