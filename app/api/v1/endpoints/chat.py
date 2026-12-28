"""
Chat API Endpoints for FASE 2
Handles all chat-related HTTP requests
"""

import logging
import traceback
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, status, Query, BackgroundTasks
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from typing import List

logger = logging.getLogger(__name__)

from app.core.database import get_db_async, AsyncSessionLocal
from app.models.user import User, UserProfile
from app.models.provider import Provider
from app.models.chat import ChatConversation as Conversation, ChatMessage  # Import with alias
from app.services.chat_service import ChatService
from app.services.block_service import BlockService, ChatUnavailable
from app.services.content_filter import ContentFilterService
from app.services.premium_service import PremiumService
from app.infra.redis import get_chat_messages_cache, set_chat_messages_cache
from app.infra.redis import get_chat_conversations_cache, set_chat_conversations_cache, invalidate_chat_cache
from app.services.notification_dispatcher import NotificationDispatcher
from app.dependencies import get_current_user
from app.api.websocket.connection_manager import connection_manager
from app.models.user import UserProfile
from app.schemas.chat import (
    ConversationResponse,
    ConversationDetailResponse,
    MessageResponse,
    MessageCreateRequest,
    ConversationListResponse,
    UserBasicResponse
)
from app.core.redis import track_distinct_set_member

router = APIRouter(tags=["chat"])


# ==================== Conversation Endpoints ====================

@router.get("/conversations", response_model=ConversationListResponse)
async def get_conversations(
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_async)
):
    """Get all conversations for the current user (as client or provider)"""
    try:
        service = ChatService(db)
        provider_id = None
        if current_user.role == "PROVIDER":
            provider_result = await db.execute(
                select(Provider).where(Provider.user_id == current_user.id)
            )
            provider = provider_result.scalar_one_or_none()
            if provider:
                provider_id = provider.id
        # Intentar cache
        cached = get_chat_conversations_cache(current_user.id, provider_id or 0, skip, limit)
        if cached:
            try:
                response_cached = ConversationListResponse(**cached)
                logger.info(f"✅ [CACHE] Chat conversations hit ({current_user.id}, {provider_id}, {skip}, {limit})")
                return response_cached
            except Exception:
                logger.warning("[CACHE] Chat conversations con formato inválido, se ignora", exc_info=True)
        conversations, total = await service.get_user_conversations(
            user_id=current_user.id,
            provider_id=provider_id,
            skip=skip,
            limit=limit
        )

        # Bulk queries: 2 queries reemplazan 2×N queries individuales
        conversation_ids = [conv.id for conv in conversations]
        last_messages = await service.get_last_messages_bulk(conversation_ids)
        unread_counts = await service.get_unread_counts_bulk(conversation_ids, current_user.id)

        items = []
        for conv in conversations:
            # Identificar al otro participante
            if current_user.id == conv.client_id:
                other_user_id = conv.provider.user_id if conv.provider else None
            else:
                other_user_id = conv.client_id

            other_name = "Usuario"
            other_avatar = None

            if current_user.id == conv.client_id and conv.provider:
                other_name = conv.provider.full_name
                other_avatar = conv.provider.avatar
            elif conv.client:
                if hasattr(conv.client, 'client_profile') and conv.client.client_profile:
                    other_name = conv.client.client_profile.full_name
                    other_avatar = conv.client.client_profile.avatar
                elif conv.client.email:
                    other_name = conv.client.email.split('@')[0]

            last_msg = last_messages.get(conv.id)
            last_preview = last_msg.message_content if last_msg else "Sin mensajes"
            unread = unread_counts.get(conv.id, 0)

            items.append(ConversationResponse(
                id=conv.id,
                client_id=conv.client_id,
                provider_id=conv.provider_id,
                started_at=conv.started_at,
                ended_at=conv.ended_at,
                created_at=conv.created_at,
                updated_at=conv.updated_at,
                other_participant_id=other_user_id,
                other_participant_name=other_name,
                other_participant_avatar=other_avatar,
                last_message_preview=last_preview,
                unread_count=unread
            ))

        response = dict(total=total, skip=skip, limit=limit, items=[item.dict() for item in items])
        set_chat_conversations_cache(current_user.id, provider_id or 0, skip, limit, response)
        logger.info(f"✅ [CACHE] Guardado chat conversations ({current_user.id}, {provider_id}, {skip}, {limit})")
        return ConversationListResponse(**response)
    except Exception as e:
        logger.exception(f"[CHAT] get_conversations falló (user={current_user.id}): {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e)
        )


@router.post("/conversations/{provider_id}", response_model=ConversationDetailResponse)
async def get_or_create_conversation(
    provider_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_async)
):
    """Get existing conversation or create a new one (⚠️ PREMIUM ACCESS PROTECTED for new conversations)"""
    try:
        # Validate that provider_id exists in providers table
        provider_result = await db.execute(
            select(Provider).where(Provider.id == provider_id)
        )
        provider = provider_result.scalars().first()

        if not provider:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Proveedor con ID {provider_id} no encontrado"
            )

            # Check before consuming premium/contact quotas; the service rechecks under lock.
            await BlockService(db).require_available(current_user.id, provider.user_id)

        # Check if conversation already exists — if yes, skip premium check
        from app.models.chat import ChatConversation
        from sqlalchemy import and_
        existing = await db.execute(
            select(ChatConversation).where(
                and_(
                    ChatConversation.client_id == current_user.id,
                    ChatConversation.provider_id == provider_id,
                )
            )
        )
        conversation_exists = existing.scalar_one_or_none() is not None

        # Only validate premium when creating a NEW conversation
        if not conversation_exists and current_user.role == "CLIENT":
            premium_service = PremiumService(db)
            try:
                await premium_service.validate_provider_access(
                    client_id=current_user.id,
                    provider_id=provider_id
                )
            except HTTPException as pe:
                # Fail-open when location is unavailable (400) — block only explicit PREMIUM_REQUIRED (403)
                if pe.status_code == status.HTTP_403_FORBIDDEN:
                    raise

            if not current_user.is_premium_active:
                day_key = datetime.utcnow().strftime("%Y-%m-%d")
                contact_key = f"contact:client:provider:v2:{current_user.id}:{day_key}"
                now = datetime.now(timezone.utc)
                reset = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                ttl = max(1, int((reset - now).total_seconds()))
                allowed, contacts = track_distinct_set_member(contact_key, str(provider_id), 3, ttl)
                if not allowed:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail={
                            "code": "DAILY_CONTACT_LIMIT_REACHED",
                            "message": "Plan gratuito: máximo 3 proveedores distintos por día.",
                            "contacts_today": contacts,
                            "contact_daily_limit": 3,
                            "contacts_remaining": 0,
                            "reset_at": reset.isoformat(),
                        },
                    )

        service = ChatService(db)
        conversation = await service.get_or_create_conversation(
            client_id=current_user.id,
            provider_id=provider_id
        )
        invalidate_chat_cache(None, [current_user.id, provider.user_id])
        
        # Manual conversion to avoid serialization issues
        return ConversationDetailResponse(
            id=conversation.id,
            client_id=conversation.client_id,
            provider_id=conversation.provider_id,
            started_at=conversation.started_at,
            ended_at=conversation.ended_at,
            created_at=conversation.created_at,
            updated_at=conversation.updated_at,
            client=None,  # Placeholder - relationships loaded but not needed for now
            provider=None,  # Placeholder - relationships loaded but not needed for now
            messages=[]  # Placeholder - messages loaded but not needed for now
        )
    except ChatUnavailable:
        raise HTTPException(status_code=403, detail={"code": "CHAT_UNAVAILABLE"})
    except HTTPException:
        raise  # Re-raise HTTP exceptions
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e)
        )


@router.get("/conversations/{conversation_id}", response_model=ConversationDetailResponse)
async def get_conversation(
    conversation_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_async)
):
    """Get a specific conversation with all messages"""
    try:
        logger.debug(f"\n[DEBUG GET_CONVERSATION] Starting for conversation {conversation_id}")
        logger.debug(f"[DEBUG GET_CONVERSATION] Current user: {current_user.id}")
        
        service = ChatService(db)
        # Don't load messages here - frontend will fetch separately
        conversation = await service.get_conversation_by_id(conversation_id, include_messages=False)
        
        logger.debug(f"[DEBUG GET_CONVERSATION] Conversation found: {conversation is not None}")
        
        if not conversation:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Conversation not found"
            )
        
        # Verificar si el usuario es participante (cliente o proveedor)
        is_participant = False
        if current_user.id == conversation.client_id:
            is_participant = True
        elif current_user.role == "PROVIDER":
            # Buscar provider_id correspondiente
            provider_result = await db.execute(
                select(Provider).where(Provider.user_id == current_user.id)
            )
            provider = provider_result.scalar_one_or_none()
            if provider and provider.id == conversation.provider_id:
                is_participant = True
        if not is_participant:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to access this conversation"
            )
        
        # --- Cargar datos del CLIENT ---
        # CLIENT: users.id == conversation.client_id
        # Nombre: user_profiles.full_name (si existe), fallback email
        client_user_result = await db.execute(
            select(User).where(User.id == conversation.client_id)
        )
        client_user_obj = client_user_result.scalar_one_or_none()

        client_profile_result = await db.execute(
            select(UserProfile).where(UserProfile.user_id == conversation.client_id)
        )
        client_profile_obj = client_profile_result.scalar_one_or_none()

        # --- Cargar datos del PROVIDER ---
        # PROVIDER: providers.id == conversation.provider_id → obtener providers.user_id
        # Nombre: providers.full_name
        provider_record_result = await db.execute(
            select(Provider).where(Provider.id == conversation.provider_id)
        )
        provider_record = provider_record_result.scalar_one_or_none()

        provider_user_obj = None
        if provider_record:
            provider_user_result = await db.execute(
                select(User).where(User.id == provider_record.user_id)
            )
            provider_user_obj = provider_user_result.scalar_one_or_none()

        # --- Construir respuesta ---
        client_user = None
        provider_user = None

        if client_user_obj:
            client_name = (
                client_profile_obj.full_name
                if client_profile_obj and client_profile_obj.full_name
                else client_user_obj.email.split('@')[0]
            )
            client_user = UserBasicResponse(
                id=client_user_obj.id,
                email=client_user_obj.email,
                role=client_user_obj.role,
                status=client_user_obj.status,
                name=client_name
            )

        if provider_user_obj and provider_record:
            provider_user = UserBasicResponse(
                id=provider_user_obj.id,
                email=provider_user_obj.email,
                role=provider_user_obj.role,
                status=provider_user_obj.status,
                name=provider_record.full_name or provider_user_obj.email.split('@')[0]
            )
        
        logger.debug(f"[DEBUG GET_CONVERSATION] Returning conversation {conversation_id}")
        
        # Return conversation WITHOUT messages - frontend will fetch them separately
        response = ConversationDetailResponse(
            id=conversation.id,
            client_id=conversation.client_id,
            provider_id=conversation.provider_id,
            started_at=conversation.started_at,
            ended_at=conversation.ended_at,
            created_at=conversation.created_at,
            updated_at=conversation.updated_at,
            client=client_user,
            provider=provider_user,
            messages=[]  # Empty - frontend will fetch with separate call
        )
        logger.debug(f"[DEBUG GET_CONVERSATION] Response created successfully")
        return response
        
    except HTTPException as e:
        logger.debug(f"[DEBUG GET_CONVERSATION] HTTPException: {e.detail}")
        raise
    except Exception as e:
        logger.debug(f"[DEBUG GET_CONVERSATION] Exception: {str(e)}")
        import traceback
        logger.info(traceback.format_exc())
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e)
        )


# ==================== Message Endpoints ====================

async def require_conversation_reader(db, conversation_id, user_id):
    conversation = await ChatService(db).get_conversation_by_id(conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    provider_user_id = (await db.execute(
        select(Provider.user_id).where(Provider.id == conversation.provider_id)
    )).scalar_one_or_none()
    if user_id not in (conversation.client_id, provider_user_id):
        raise HTTPException(status_code=403, detail="Not authorized to access this conversation")
    return conversation

@router.get("/conversations/{conversation_id}/messages", response_model=List[MessageResponse])
async def get_messages(
    conversation_id: int,
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_async)
):
    """Get messages for a conversation"""
    try:
        service = ChatService(db)
        # Verify conversation exists and user is participant
        conversation = await service.get_conversation_by_id(conversation_id)
        if not conversation:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Conversation not found"
            )
        # Validar acceso correctamente para proveedores y clientes
        is_authorized = False
        if current_user.id == conversation.client_id:
            is_authorized = True
        else:
            provider = await db.execute(
                select(Provider).where(Provider.user_id == current_user.id)
            )
            provider = provider.scalar_one_or_none()
            if provider and provider.id == conversation.provider_id:
                is_authorized = True
        if not is_authorized:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to access this conversation"
            )
        # Intentar cache
        cached = get_chat_messages_cache(conversation_id, skip, limit)
        if cached:
            logger.info(f"✅ [CACHE] Chat messages hit ({conversation_id}, {skip}, {limit})")
            return [MessageResponse(**msg) for msg in cached]
        messages, total = await service.get_conversation_messages(
            conversation_id=conversation_id,
            skip=skip,
            limit=limit
        )
        result = [MessageResponse(
            id=msg.id,
            conversation_id=msg.conversation_id,
            sender_id=msg.sender_id,
            message_content=msg.message_content,
            is_read=msg.is_read,
            created_at=msg.created_at,
            updated_at=msg.updated_at,
            sender=None
        ).dict() for msg in messages]
        set_chat_messages_cache(conversation_id, skip, limit, result)
        logger.info(f"✅ [CACHE] Guardado chat messages ({conversation_id}, {skip}, {limit})")
        return [MessageResponse(**msg) for msg in result]
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e)
        )


@router.post("/conversations/{conversation_id}/messages", response_model=MessageResponse)
async def send_message(
    conversation_id: int,
    request: MessageCreateRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_async)
):
    """Send a message in a conversation"""
    try:
        service = ChatService(db)
        # Verify conversation and user is participant
        conversation = await service.get_conversation_by_id(conversation_id)
        if not conversation:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Conversation not found"
            )
        # Validar acceso correctamente para proveedores y clientes
        is_authorized = False
        sender_id = current_user.id
        if current_user.id == conversation.client_id:
            is_authorized = True
        else:
            provider = await db.execute(
                select(Provider).where(Provider.user_id == current_user.id)
            )
            provider = provider.scalar_one_or_none()
            if provider and provider.id == conversation.provider_id:
                is_authorized = True
                sender_id = current_user.id
        if not is_authorized:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to send messages in this conversation"
            )

        await BlockService(db).conversation_participants(conversation, current_user.id)

        # Backend source of truth: validar contenido ofensivo antes de guardar/enviar.
        filter_service = ContentFilterService(db)
        moderation = await filter_service.validate_text(request.content)
        if moderation.blocked:
            message = filter_service.build_blocked_message(
                moderation.matches, "El mensaje contiene terminos no permitidos."
            )
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "code": "OFFENSIVE_CONTENT_BLOCKED",
                    "field": "content",
                    "message": message,
                    "matches": [m.model_dump() for m in moderation.matches],
                },
            )

        # Send message
        message = await service.send_message(
            conversation_id=conversation_id,
            sender_id=sender_id,
            content=request.content
        )
        provider_user_id = (await db.execute(
            select(Provider.user_id).where(Provider.id == conversation.provider_id)
        )).scalar_one_or_none()
        invalidate_chat_cache(conversation_id, [conversation.client_id, provider_user_id])
        # Determine recipient (the other participant) — usando User.id en ambos casos
        # conversation.client_id ya es User.id
        # conversation.provider_id es Provider.id → hay que resolver el User.id del proveedor
        if current_user.id == conversation.client_id:
            # Emisor=cliente → destinatario=proveedor, resolver User.id
            p_result = await db.execute(
                select(Provider).where(Provider.id == conversation.provider_id)
            )
            provider_rec = p_result.scalar_one_or_none()
            recipient_user_id = provider_rec.user_id if provider_rec else None
        else:
            # Emisor=proveedor → destinatario=cliente, ya es User.id
            recipient_user_id = conversation.client_id

        # Load recipient user
        recipient = None
        if recipient_user_id:
            recipient_result = await db.execute(
                select(User).where(User.id == recipient_user_id)
            )
            recipient = recipient_result.scalars().first()

        # Obtener nombre del emisor con query directa (evita lazy-load issues en async)
        try:
            profile_result = await db.execute(
                select(UserProfile).where(UserProfile.user_id == current_user.id)
            )
            profile = profile_result.scalar_one_or_none()
            sender_name = profile.full_name if profile else current_user.email
        except Exception:
            sender_name = current_user.email

        # Broadcast mensaje por WebSocket a todos en la sala
        try:
            ws_payload = {
                **connection_manager.format_chat_message(
                    message_id=message.id,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    content=message.message_content,
                    timestamp=message.created_at,
                ),
                "channel": "chat",
                "conversation_id": conversation_id,
                "content_flagged": moderation.flagged,
            }
            await connection_manager.broadcast_to_chat_room(
                conversation_id, ws_payload
            )
        except Exception as e:
            logger.error(f"WS broadcast_to_chat_room failed for conv {conversation_id}: {e}", exc_info=True)

        # Broadcast notificación WS al destinatario para actualizar el sidebar
        if recipient_user_id:
            try:
                notif_payload = {
                    **connection_manager.format_notification(
                        notification_id=message.id,
                        notification_type="message",
                        title="Nuevo mensaje",
                        content=f"Tienes un nuevo mensaje de {sender_name}",
                        related_entity_id=conversation_id,
                    ),
                    "channel": "notification",
                }
                await connection_manager.broadcast_to_user(recipient_user_id, notif_payload)
            except Exception as e:
                logger.warning(f"WS notification failed for user {recipient_user_id}: {e}")

        # Dispatch notification en background (persiste Notification en BD +
        # SMS/WhatsApp, no-op si ya está en línea).
        # IMPORTANTE: NO reutilizar `db` aquí. BackgroundTasks corre DESPUES de
        # que FastAPI cierra la sesión de la dependencia (get_db_async hace
        # `finally: await session.close()` al terminar el request), por lo que
        # usar `db` revienta en silencio (el except Exception la traga) y la
        # notificación NUNCA se persiste ni se envia SMS/WhatsApp. Se abre una
        # sesión nueva e independiente, igual que en workers/notification_event_handler.py.
        if recipient:
            sender_user_id = current_user.id
            new_message_id = message.id

            async def send_notification():
                try:
                    async with AsyncSessionLocal() as bg_db:
                        bg_recipient = (await bg_db.execute(
                            select(User).where(User.id == recipient_user_id)
                        )).scalar_one_or_none()
                        bg_sender = (await bg_db.execute(
                            select(User).where(User.id == sender_user_id)
                        )).scalar_one_or_none()
                        bg_conversation = (await bg_db.execute(
                            select(Conversation).where(Conversation.id == conversation_id)
                        )).scalar_one_or_none()
                        bg_message = (await bg_db.execute(
                            select(ChatMessage).where(ChatMessage.id == new_message_id)
                        )).scalar_one_or_none()

                        if bg_recipient and bg_sender and bg_conversation and bg_message and not await BlockService(bg_db).is_blocked(sender_user_id, recipient_user_id):
                            dispatcher = NotificationDispatcher(bg_db)
                            await dispatcher.dispatch_chat_message(
                                message=bg_message,
                                recipient=bg_recipient,
                                sender=bg_sender,
                                conversation=bg_conversation
                            )
                except Exception:
                    logger.exception("Background chat notification dispatch failed")
            background_tasks.add_task(send_notification)
        
        # Manual conversion to avoid serialization issues
        sender_data = None
        if message.sender:
            sender_data = UserBasicResponse(
                id=message.sender.id,
                email=message.sender.email,
                role=message.sender.role,
                status=message.sender.status
            )
        
        response = MessageResponse(
            id=message.id,
            conversation_id=message.conversation_id,
            sender_id=message.sender_id,
            message_content=message.message_content,
            is_read=message.is_read,
            created_at=message.created_at,
            updated_at=message.updated_at,
            sender=sender_data
        )
        return response
    except ChatUnavailable:
        raise HTTPException(status_code=403, detail={"code": "CHAT_UNAVAILABLE"})
    except HTTPException as e:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e)
        )


@router.get("/unread-count")
async def get_unread_count(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_async)
):
    """Total de mensajes no leídos en todas las conversaciones del usuario."""
    try:
        service = ChatService(db)
        # Obtener todas las conversaciones del usuario
        provider_id = None
        if current_user.role == "PROVIDER":
            from sqlalchemy import select as _select
            p_result = await db.execute(_select(Provider).where(Provider.user_id == current_user.id))
            p = p_result.scalar_one_or_none()
            if p:
                provider_id = p.id
        conversations, _ = await service.get_user_conversations(
            user_id=current_user.id, provider_id=provider_id, skip=0, limit=500
        )
        conv_ids = [c.id for c in conversations]
        counts = await service.get_unread_counts_bulk(conv_ids, current_user.id)
        total = sum(counts.values())
        return {"count": total}
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@router.put("/conversations/{conversation_id}/read")
async def mark_conversation_read(
    conversation_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_async)
):
    """Marca todos los mensajes de una conversación como leídos (alias PUT de /read-all)."""
    try:
        await require_conversation_reader(db, conversation_id, current_user.id)
        service = ChatService(db)
        count = await service.mark_conversation_messages_as_read(
            conversation_id=conversation_id,
            reader_id=current_user.id
        )
        invalidate_chat_cache(conversation_id, [current_user.id])
        return {"status": "success", "marked_read": count}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@router.post("/conversations/{conversation_id}/read-all")
async def mark_all_messages_as_read(
    conversation_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_async)
):
    """Mark all messages in a conversation as read for the current user"""
    try:
        await require_conversation_reader(db, conversation_id, current_user.id)
        service = ChatService(db)
        count = await service.mark_conversation_messages_as_read(
            conversation_id=conversation_id,
            reader_id=current_user.id
        )
        invalidate_chat_cache(conversation_id, [current_user.id])
        return {"status": "success", "marked_read": count}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e)
        )


@router.put("/messages/{message_id}/read")
async def mark_message_as_read(
    message_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_async)
):
    """Mark a message as read"""
    try:
        message = (await db.execute(select(ChatMessage).where(ChatMessage.id == message_id))).scalar_one_or_none()
        if message is None:
            raise HTTPException(status_code=404, detail="Message not found")
        await require_conversation_reader(db, message.conversation_id, current_user.id)
        if message.sender_id == current_user.id:
            raise HTTPException(status_code=403, detail="Cannot mark own message as read")
        service = ChatService(db)
        success = await service.mark_message_as_read(message_id)
        
        if not success:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Message not found"
            )
        
        return {"status": "success", "message": "Message marked as read"}
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e)
        )


@router.delete("/messages/{message_id}")
async def delete_message(
    message_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_async)
):
    """Delete a message (only sender can delete)"""
    try:
        service = ChatService(db)
        success = await service.delete_message(
            message_id=message_id,
            user_id=current_user.id
        )
        
        if not success:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Message not found"
            )
        
        return {"status": "success", "message": "Message deleted"}
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e)
        )
