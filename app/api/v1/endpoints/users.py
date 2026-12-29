from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import update, delete, select
from datetime import datetime, timedelta, timezone
import logging
import time
from fastapi.concurrency import run_in_threadpool
from app.core.database import get_db_async
from app.core.redis import get_counter, get_set_count, cache_set
from app.dependencies import get_current_active_user
from app.models.user import User, UserProfile
from app.models.provider import Provider, ServiceProvider
from app.models.document import UserDocument, ProviderVerification, Gallery
from app.models.notification import Notification
from app.models.service_view_event import ServiceViewEvent
from app.models.transaction import Transaction
from app.models.user_block import UserBlock
from app.schemas.user import UserDetailResponse, UserProfileUpdate
from app.services.client_service import ClientService
from pydantic import BaseModel

router = APIRouter()
logger = logging.getLogger(__name__)

# Los tokens emitidos antes de la eliminacion dejan de valer (refresh incluido, 60 dias > su vigencia)
_DELETED_SESSION_REVOKE_TTL = 60 * 24 * 3600
_PENDING_ASSETS_TTL = 30 * 24 * 3600


def _destroy_cloud_assets(public_ids: list[str]) -> list[str]:
    """Elimina imagenes en Cloudinary; devuelve los public_id que no se pudieron borrar."""
    from app.core.cloudinary_client import delete_image

    failed: list[str] = []
    for public_id in public_ids:
        try:
            result = delete_image(public_id)
            if result.get("result") not in ("ok", "not found"):
                failed.append(public_id)
        except Exception:
            failed.append(public_id)
    return failed

# ====================== SCHEMAS ======================
class AvatarUpdateRequest(BaseModel):
    avatar_url: str

class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str

# ====================== ENDPOINTS ======================

@router.get("/me/search-stats")
async def get_my_search_stats(
    current_user: User = Depends(get_current_active_user),
):
    """Conteo real de búsquedas realizadas HOY (UTC) por el cliente autenticado.

    Fuente: contador en Redis incrementado en providers.py (text-search, nearby/service,
    nearby/services). No aplica a PROVIDER (siempre devuelve 0).
    """
    if current_user.role != "CLIENT":
        return {
            "searches_today": 0,
            "daily_limit": None,
            "contacts_today": 0,
            "contact_daily_limit": None,
            "contacts_remaining": None,
            "reset_at": None,
            "reset_in_seconds": 0,
        }

    day_key = datetime.utcnow().strftime("%Y-%m-%d")
    search_key = f"search:client:count:{current_user.id}:{day_key}"
    contact_key = f"contact:client:provider:v2:{current_user.id}:{day_key}"
    searches = get_counter(search_key)
    contacts = get_set_count(contact_key)

    now = datetime.now(timezone.utc)
    reset = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    reset_seconds = max(0, int((reset - now).total_seconds()))

    is_free = not current_user.is_premium_active
    search_limit = 3 if is_free else None
    contact_limit = 3 if is_free else None

    return {
        "searches_today": searches,
        "daily_limit": search_limit,
        "contacts_today": contacts,
        "contact_daily_limit": contact_limit,
        "contacts_remaining": max(0, contact_limit - contacts) if contact_limit is not None else None,
        "reset_at": reset.isoformat(),
        "reset_in_seconds": reset_seconds,
    }

@router.get("/me", response_model=UserDetailResponse)
async def read_user_me(
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db_async)
):
    """
    Obtener perfil completo del usuario actual (Cliente)
    """
    if current_user.role == "CLIENT":
        client_service = ClientService(db)
        return await client_service.get_client_profile(current_user.id)
    
    return UserDetailResponse(
        id=current_user.id,
        email=current_user.email,
        role=current_user.role,
        status=current_user.status,
        created_at=current_user.created_at,
        profile=None
    )

@router.patch("/me", response_model=UserDetailResponse)
async def update_user_me(
    profile_update: UserProfileUpdate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db_async)
):
    """
    Actualizar perfil del usuario actual (Solo Clientes por ahora)
    """
    if current_user.role != "CLIENT":
         raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only clients can update their profile via this endpoint"
        )
        
    client_service = ClientService(db)
    return await client_service.update_client_profile(current_user.id, profile_update)


# ====================== SETTINGS ENDPOINTS ======================

@router.put("/me/avatar")
async def update_avatar(
    request: AvatarUpdateRequest,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db_async)
):
    """
    Actualizar foto de perfil del usuario actual.
    Acepta URL de Cloudinary.
    """
    try:
        # Actualizar avatar en user_profiles
        if current_user.role == "CLIENT":
            stmt = update(UserProfile).where(
                UserProfile.user_id == current_user.id
            ).values(avatar=request.avatar_url)
        elif current_user.role == "PROVIDER":
            stmt = update(Provider).where(
                Provider.user_id == current_user.id
            ).values(avatar=request.avatar_url)
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid user role"
            )
        
        await db.execute(stmt)
        await db.commit()
        
        return {
            "success": True,
            "message": "Avatar actualizado correctamente",
            "avatar_url": request.avatar_url
        }
    except Exception as e:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al actualizar avatar: {str(e)}"
        )


@router.put("/me/password")
async def change_password(
    request: PasswordChangeRequest,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db_async)
):
    """
    Cambiar contraseña del usuario actual.
    Requiere contraseña actual para validar.
    """
    from app.services.auth_service import AuthService
    
    if not request.current_password or not request.new_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Se requieren contraseña actual y nueva"
        )
    
    if len(request.new_password) < 8:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="La nueva contraseña debe tener al menos 8 caracteres"
        )
    
    # Verificar contraseña actual
    auth_service = AuthService(db)
    if not auth_service.verify_password(request.current_password, current_user.password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Contraseña actual incorrecta"
        )
    
    try:
        # Hash nueva contraseña
        new_hashed = auth_service.get_password_hash(request.new_password)
        
        # Actualizar en BD
        stmt = update(User).where(
            User.id == current_user.id
        ).values(password=new_hashed)
        
        await db.execute(stmt)
        await db.commit()
        
        return {
            "success": True,
            "message": "Contraseña actualizada correctamente. Por favor, inicia sesión nuevamente."
        }
    except Exception as e:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al cambiar contraseña: {str(e)}"
        )


@router.delete("/me", status_code=status.HTTP_204_NO_CONTENT)
async def delete_account(
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db_async)
):
    """
    Elimina la cuenta del usuario autenticado (requerido por Google Play /
    App Store: eliminación de cuenta disponible dentro de la app).

    No se borra físicamente el registro de `users` por integridad
    referencial (reservas, transacciones y mensajes de chat de la otra
    parte deben conservarse). En su lugar:
      - Se anonimizan todos los datos personales identificables (nombre,
        email, teléfono, foto, RUN, bio, tokens OAuth).
      - Se eliminan físicamente los documentos de verificación de identidad
        (selfie, cédula) almacenados en `user_documents`/`provider_verification`.
      - La cuenta pasa a estado DELETED, lo que bloquea el login de forma
        inmediata (ver `get_current_active_user`).

    Reservas, transacciones y mensajes de chat se conservan (asociados a la
    cuenta ya anonimizada) por obligaciones legales/contables y para no
    romper el historial de la otra parte (proveedor/cliente).
    """
    anon_email = f"deleted_user_{current_user.id}@deleted.bappsearch.com"
    user_id = current_user.id
    asset_ids: list[str] = []

    try:
        # Recolectar los archivos en la nube ANTES de borrar sus filas
        asset_ids.extend(
            pid for pid in (await db.execute(
                select(UserDocument.cloudinary_public_id).where(UserDocument.user_id == user_id)
            )).scalars().all() if pid
        )

        await db.execute(
            update(User).where(User.id == user_id).values(
                email=anon_email,
                password=None,
                status="DELETED",
                deleted_at=datetime.utcnow(),
                oauth_provider=None,
                oauth_id=None,
                oauth_avatar_url=None,
                reset_token=None,
                reset_token_expiration=None,
                email_verification_token=None,
                email_verification_expiration=None,
                email_opt_in=False,
            )
        )

        if current_user.role == "CLIENT":
            await db.execute(
                update(UserProfile).where(UserProfile.user_id == user_id).values(
                    full_name="Usuario eliminado",
                    phone=None,
                    avatar=None,
                    bio=None,
                )
            )
        elif current_user.role == "PROVIDER":
            provider_id = (
                await db.execute(
                    select(Provider.id).where(Provider.user_id == user_id)
                )
            ).scalar_one_or_none()

            await db.execute(
                update(Provider).where(Provider.user_id == user_id).values(
                    full_name="Usuario eliminado",
                    phone=None,
                    avatar=None,
                    bio=None,
                    run=None,
                    identity_document_url=None,
                    selfie_url=None,
                )
            )

            if provider_id is not None:
                asset_ids.extend(
                    pid for pid in (await db.execute(
                        select(Gallery.cloudinary_public_id).where(Gallery.provider_id == provider_id)
                    )).scalars().all() if pid
                )
                for portfolio in (await db.execute(
                    select(ServiceProvider.portfolio_images).where(ServiceProvider.provider_id == provider_id)
                )).scalars().all():
                    for image in portfolio or []:
                        if isinstance(image, dict) and image.get("public_id"):
                            asset_ids.append(image["public_id"])

                await db.execute(
                    delete(ProviderVerification).where(ProviderVerification.provider_id == provider_id)
                )
                await db.execute(delete(Gallery).where(Gallery.provider_id == provider_id))
                # Los servicios publicados dejan de ser visibles y pierden los datos de contacto/ubicacion
                await db.execute(
                    update(ServiceProvider).where(ServiceProvider.provider_id == provider_id).values(
                        business_name="Servicio eliminado",
                        description=None,
                        address="",
                        latitude=0,
                        longitude=0,
                        phone="",
                        is_available=False,
                        location=None,
                        portfolio_images=None,
                    )
                )

        # Borrado fisico de documentos de identidad/selfies (dato sensible,
        # no solo anonimizacion)
        await db.execute(
            delete(UserDocument).where(UserDocument.user_id == user_id)
        )
        # Datos personales sin obligacion de conservacion
        await db.execute(delete(Notification).where(Notification.user_id == user_id))
        await db.execute(delete(UserBlock).where(
            (UserBlock.blocker_id == user_id) | (UserBlock.blocked_id == user_id)
        ))
        await db.execute(
            update(ServiceViewEvent).where(ServiceViewEvent.viewer_user_id == user_id).values(viewer_user_id=None)
        )
        # Las transacciones se conservan (obligacion contable) sin datos del dispositivo/red
        await db.execute(
            update(Transaction).where(Transaction.user_id == user_id).values(
                ip_address=None, user_agent=None, device_info=None
            )
        )

        await db.commit()
    except Exception:
        await db.rollback()
        logger.exception("Account deletion failed for user_id=%s", user_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="No fue posible eliminar la cuenta. Intenta nuevamente."
        )

    # Revocar todas las sesiones emitidas hasta ahora (access y refresh)
    cache_set(f"security:revoke:user:{user_id}:after", int(time.time()), ttl=_DELETED_SESSION_REVOKE_TTL)

    # Borrado en Cloudinary tras confirmar la base de datos. Si falla, los public_id quedan
    # pendientes de reintento (no se afirma borrado completo) y se registra solo el conteo.
    if asset_ids:
        failed = await run_in_threadpool(_destroy_cloud_assets, asset_ids)
        if failed:
            cache_set(f"account-deletion:pending-assets:{user_id}", failed, ttl=_PENDING_ASSETS_TTL)
            logger.error(
                "Account deletion user_id=%s: %s of %s cloud assets pending deletion",
                user_id, len(failed), len(asset_ids),
            )

    return None
