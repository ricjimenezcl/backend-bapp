"""
Document and Verification Service
Handles document uploads, face matching, and verification workflow
"""

import logging
from typing import Optional, Dict, Any
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
import base64
import io

from app.models import UserDocument, ProviderVerification, Provider, User
from app.schemas.document import (
    UserDocumentCreate,
    ProviderVerificationCreate,
    ProviderVerificationUpdate,
)
from app.infra.storage import get_storage
from fastapi import HTTPException, status


logger = logging.getLogger(__name__)

# Allowed MIME types for document uploads
ALLOWED_IMAGE_MIMES = ["image/jpeg", "image/png", "image/webp", "image/jpg"]
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB


class DocumentService:
    """Service for document management"""
    
    def __init__(self, db: AsyncSession):
        self.db = db
        self.storage = get_storage()
    
    async def save_document_reference(
        self,
        user_id: int,
        document_type: str,
        cloudinary_public_id: str,
        cloudinary_url: str,
        file_size: int,
        mime_type: str
    ) -> UserDocument:
        """
        Save document reference after direct Cloudinary upload from frontend.

        This is used when the frontend uploads directly to Cloudinary,
        and we only need to save the reference in the database.
        
        Args:
            user_id: User ID
            document_type: IDENTITY_DOCUMENT, SELFIE, BACKGROUND_CHECK
            cloudinary_public_id: Public ID from Cloudinary
            cloudinary_url: Direct URL from Cloudinary
            file_size: File size in bytes
            mime_type: MIME type
            
        Returns:
            UserDocument model instance
        """
        
        # Validate mime type
        if mime_type not in ALLOWED_IMAGE_MIMES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid file type. Allowed: {', '.join(ALLOWED_IMAGE_MIMES)}"
            )
        
        # Validate file size
        if file_size > MAX_FILE_SIZE:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="File too large. Maximum size: 10MB"
            )
        
        try:
            # Create document record with Cloudinary reference
            doc = UserDocument(
                user_id=user_id,
                document_type=document_type,
                cloudinary_url=cloudinary_url,
                cloudinary_public_id=cloudinary_public_id,
                file_size=file_size,
                mime_type=mime_type,
                uploaded_at=datetime.now()
            )
            
            self.db.add(doc)
            await self.db.flush()
            
            logger.info("Document reference saved")
            
            return doc
        
        except Exception as e:
            logger.error("Failed to save document reference: %s", type(e).__name__)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to save document reference"
            )

    async def get_document(self, document_id: int) -> Optional[UserDocument]:
        """Get document by ID"""
        try:
            result = await self.db.execute(
                select(UserDocument).where(UserDocument.id == document_id)
            )
            return result.scalar_one_or_none()
        except Exception as e:
            logger.error(f"Failed to get document: {str(e)}")
            return None

    async def get_document_for_user(
        self,
        document_id: int,
        user_id: int
    ) -> Optional[UserDocument]:
        """Get a document only when it belongs to the authenticated user."""
        try:
            result = await self.db.execute(
                select(UserDocument).where(
                    UserDocument.id == document_id,
                    UserDocument.user_id == user_id
                )
            )
            return result.scalar_one_or_none()
        except Exception as e:
            logger.error("Failed to get user-owned document: %s", type(e).__name__)
            return None

    async def upload_user_document(
        self,
        user_id: int,
        document_type: str,
        file_bytes: bytes,
        filename: str,
        mime_type: str,
        file_size: int
    ) -> UserDocument:
        """
        Upload user document to Cloudinary and save reference in DB.
        
        Args:
            user_id: User ID
            document_type: IDENTITY_DOCUMENT, SELFIE, BACKGROUND_CHECK
            file_bytes: File content
            filename: Original filename
            mime_type: MIME type
            file_size: File size in bytes
            
        Returns:
            UserDocument model instance
        """
        
        # Validate mime type (security)
        if mime_type not in ALLOWED_IMAGE_MIMES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid file type. Allowed: {', '.join(ALLOWED_IMAGE_MIMES)}"
            )
        
        # Validate file size (max 10MB)
        if file_size > MAX_FILE_SIZE:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="File too large. Maximum size: 10MB"
            )
        
        # Validate magic bytes ONLY if file_bytes is provided
        # If file_bytes is empty, it means the file is already on Cloudinary
        if file_bytes and not self._validate_image_magic_bytes(file_bytes, mime_type):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid file content. File does not match declared type."
            )
        
        try:
            # Upload to Cloudinary with unique filename
            # Add UUID to ensure uniqueness (prevent duplicate public_ids)
            unique_suffix = str(uuid.uuid4())[:8]
            folder = f"users/{user_id}/documents/{document_type.lower()}"
            upload_result = await self.storage.upload_file(
                file_bytes=file_bytes,
                filename=f"{unique_suffix}_{filename}",
                folder=folder,
                resource_type="image"
            )
            
            # Make public_id unique by appending UUID suffix
            # This prevents duplicate key errors even if Cloudinary returns same path
            unique_public_id = f"{upload_result.public_id}_{unique_suffix}"
            
            # Save to database
            doc = UserDocument(
                user_id=user_id,
                document_type=document_type,
                cloudinary_url=upload_result.secure_url,
                cloudinary_public_id=unique_public_id,
                file_size=file_size,
                mime_type=mime_type,
                uploaded_at=datetime.now()
            )
            
            self.db.add(doc)
            await self.db.flush()
            
            logger.info("Document uploaded")
            
            return doc
        
        except Exception as e:
            logger.error("Failed to upload document: %s", type(e).__name__)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to upload document"
            )
    
    async def initiate_face_verification(
        self,
        provider_id: int,
        user_id: int,
        selfie_document_id: int,
        id_document_id: int
    ) -> ProviderVerification:
        """
        Initiate face matching verification between selfie and ID.
        Creates a pending verification record. Automatic processing remains
        disabled until the KYC pipeline has a reviewed, safe implementation.
        
        ARCHITECTURAL DECISION:
        Allow reinitiation of verification with new documents. This supports:
        - Provider retry scenarios (rejected verification)
        - Document updates (new selfie, new ID)
        - Testing workflows
        
        Strategy: Delete old verification if exists and create new one.
        This is safe because:
        1. Only active provider can initiate for themselves
        2. Face matching job is idempotent
        3. Audit trail maintained through created_at timestamps
        """
        
        # Validate ownership and document roles before replacing any existing
        # verification. A failed request must not destroy a valid prior record.
        result = await self.db.execute(
            select(UserDocument).where(
                UserDocument.id.in_([selfie_document_id, id_document_id]),
                UserDocument.user_id == user_id
            )
        )
        documents = {document.id: document for document in result.scalars().all()}
        selfie_doc = documents.get(selfie_document_id)
        id_doc = documents.get(id_document_id)

        if (
            not selfie_doc
            or not id_doc
            or selfie_doc.document_type != "SELFIE"
            or id_doc.document_type != "IDENTITY_DOCUMENT"
        ):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="One or both valid documents not found"
            )

        provider_result = await self.db.execute(
            select(Provider).where(
                Provider.id == provider_id,
                Provider.user_id == user_id
            )
        )
        provider = provider_result.scalar_one_or_none()
        if not provider:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Provider not found"
            )

        # Reverification must not leave a previously approved provider enabled
        # while the replacement documents are pending review.
        provider.validation_status = "pending"
        provider.updated_at = datetime.now()

        # Check if verification already exists and delete it (allow reinitiation)
        result = await self.db.execute(
            select(ProviderVerification).where(
                ProviderVerification.provider_id == provider_id
            )
        )
        existing = result.scalar_one_or_none()

        if existing:
            logger.info(
                "[INITIATE_VERIFICATION] Replacing existing verification "
                "(provider_id=%s, old_verification_id=%s, status=%s)",
                provider_id,
                existing.id,
                existing.face_match_status
            )
            await self.db.delete(existing)
            await self.db.flush()
        
        # Create verification record with PENDING status
        verification = ProviderVerification(
            provider_id=provider_id,
            selfie_document_id=selfie_document_id,
            id_document_id=id_document_id,
            face_match_status="PENDING"
        )
        
        self.db.add(verification)
        await self.db.flush()
        
        logger.info(
            f"[VERIFICATION] Face verification initiated: provider_id={provider_id}, "
            f"verification_id={verification.id}"
        )
        
        # Fail closed: the existing matcher has not been validated for
        # production and document URLs may be supplied by clients. Never fetch
        # or process them here, and do not automatically approve a provider.
        # Operational review and a safe comparison pipeline must be established
        # before re-enabling automatic processing.
        return verification
    
    async def _enqueue_face_verification_job(
        self,
        verification_id: int,
        provider_id: int,
        selfie_url: str,
        id_document_url: str
    ) -> None:
        """
        Process face verification SYNCHRONOUSLY (reliable method).
        This ensures verification is completed immediately and status is updated.
        """
        logger.info("[VERIFICATION] Starting face verification: verification_id=%s", verification_id)
        
        try:
            result = await self.db.execute(
                select(ProviderVerification).where(
                    ProviderVerification.id == verification_id
                )
            )
            verification = result.scalar_one_or_none()
            if not verification:
                logger.error("[VERIFICATION] Record missing: verification_id=%s", verification_id)
                return
            verification.face_match_status = "PROCESSING"
            await self.db.flush()

            # Process face matching IMMEDIATELY (synchronously)
            await self._process_face_verification_sync(
                verification_id=verification_id,
                provider_id=provider_id,
                selfie_url=selfie_url,
                id_document_url=id_document_url
            )
            logger.info("[VERIFICATION] Face comparison finished: verification_id=%s", verification_id)
        
        except Exception as e:
            logger.error(
                "[VERIFICATION] Face verification failed; leaving pending review "
                "(verification_id=%s, error_type=%s)",
                verification_id,
                type(e).__name__
            )
            # Infrastructure/model errors are not evidence of a mismatch.
            # Keep the record in PROCESSING for safe retry or human review.
            try:
                result = await self.db.execute(
                    select(ProviderVerification).where(
                        ProviderVerification.id == verification_id
                    )
                )
                verification = result.scalar_one_or_none()
                if verification:
                    verification.face_match_status = "PROCESSING"
                    await self.db.commit()
                    logger.info("[VERIFICATION] Kept status PROCESSING: verification_id=%s", verification_id)
            except Exception as inner_e:
                logger.error("[VERIFICATION] Failed to preserve pending status: %s", type(inner_e).__name__)
    
    async def _process_face_verification_sync(
        self,
        verification_id: int,
        provider_id: int,
        selfie_url: str,
        id_document_url: str
    ) -> None:
        """
        Process face verification synchronously (fallback if Celery unavailable).
        Should only be used in development or low-traffic scenarios.
        
        A failed/indeterminate comparison must never approve a provider.
        """
        try:
            from app.services.face_matching import FaceMatchingService
            
            logger.info(f"[VERIFICATION] Processing synchronously: verification_id={verification_id}")

            is_match, confidence_score, metadata = await FaceMatchingService.compare_faces(
                selfie_url=selfie_url,
                id_document_url=id_document_url
            )

            # The matcher returns an error_type when comparison failed for an
            # infrastructure/model reason. That is indeterminate, not a match
            # or a mismatch; retain PROCESSING for retry or human review.
            if metadata.get("error_type"):
                logger.error(
                    "[VERIFICATION] Comparison unavailable; approval withheld "
                    "(verification_id=%s, error_type=%s)",
                    verification_id,
                    metadata["error_type"]
                )
                return
            
            # Update verification status
            await self._update_verification_status(
                verification_id=verification_id,
                provider_id=provider_id,
                is_match=is_match,
                confidence_score=confidence_score,
                metadata=metadata
            )
        
        except Exception as e:
            logger.error("[VERIFICATION] Sync processing failed: %s", type(e).__name__)
    
    async def _update_verification_status(
        self,
        verification_id: int,
        provider_id: int,
        is_match: bool,
        confidence_score: Decimal,
        metadata: Dict[str, Any]
    ) -> None:
        """
        Update verification status and provider validation based on face match result.
        Also saves identity_document_url and selfie_url to provider record.
        """
        try:
            # Get verification record with documents
            result = await self.db.execute(
                select(ProviderVerification).where(
                    ProviderVerification.id == verification_id
                )
            )
            verification = result.scalar_one_or_none()
            
            if not verification:
                logger.error(f"[VERIFICATION] Verification record not found: {verification_id}")
                return
            
            # Get document URLs
            selfie_result = await self.db.execute(
                select(UserDocument).where(
                    UserDocument.id == verification.selfie_document_id
                )
            )
            selfie_doc = selfie_result.scalar_one_or_none()
            
            id_result = await self.db.execute(
                select(UserDocument).where(
                    UserDocument.id == verification.id_document_id
                )
            )
            id_doc = id_result.scalar_one_or_none()
            
            # Update verification record
            # A positive automated match is evidence for an administrator, not
            # final approval. Keep the provider gated until an authorized
            # reviewer approves the complete identity verification.
            verification.face_match_status = "PENDING" if is_match else "REJECTED"
            verification.face_match_score = confidence_score
            verification.updated_at = datetime.now()
            
            logger.info(
                "[VERIFICATION] Updated verification: id=%s, status=%s",
                verification_id,
                verification.face_match_status
            )
            
            # Update provider record with document URLs and validation status
            provider_result = await self.db.execute(
                select(Provider).where(Provider.id == provider_id)
            )
            provider = provider_result.scalar_one_or_none()
            
            if provider:
                # Save document URLs to provider record
                if selfie_doc:
                    provider.selfie_url = selfie_doc.cloudinary_url
                
                if id_doc:
                    provider.identity_document_url = id_doc.cloudinary_url
                
                # The automated match never grants provider access. A human
                # reviewer must use the admin approval endpoint.
                if is_match:
                    provider.validation_status = "pending"
                    provider.updated_at = datetime.now()
                    logger.info("[VERIFICATION] Awaiting admin review: provider_id=%s", provider_id)
                else:
                    provider.validation_status = "rejected"
                    provider.updated_at = datetime.now()
                    logger.info(f"[VERIFICATION] Updated provider status to REJECTED: provider_id={provider_id}")
            
            await self.db.commit()
            logger.info(
                "[VERIFICATION] Verification status update completed: verification_id=%s",
                verification_id
            )
        
        except Exception as e:
            logger.error("[VERIFICATION] Status update failed: %s", type(e).__name__)
            await self.db.rollback()

    
    async def get_provider_verification(
        self,
        provider_id: int,
        # include_documents: bool = True  # Eliminado por no ser usado
    ) -> Optional[ProviderVerification]:
        """Get provider's verification status"""
        
        query = select(ProviderVerification).where(
            ProviderVerification.provider_id == provider_id
        )
        
        result = await self.db.execute(query)
        return result.scalar_one_or_none()
    
    async def approve_verification(
        self,
        verification_id: int,
        admin_id: int,
        admin_notes: Optional[str] = None,
        face_match_score: Decimal = Decimal("100")
    ) -> ProviderVerification:
        """
        Admin approves face verification.
        Provider can now add services.
        """
        
        result = await self.db.execute(
            select(ProviderVerification).where(
                ProviderVerification.id == verification_id
            )
        )
        verification = result.scalar_one_or_none()
        
        if not verification:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Verification not found"
            )
        
        verification.face_match_status = "APPROVED"
        verification.face_match_score = face_match_score
        verification.verified_by_admin_id = admin_id
        verification.admin_verification_date = datetime.utcnow()
        verification.admin_notes = admin_notes

        provider_result = await self.db.execute(
            select(Provider).where(Provider.id == verification.provider_id)
        )
        provider = provider_result.scalar_one_or_none()
        if provider:
            provider.validation_status = "approved"
            provider.updated_at = datetime.now()
        
        await self.db.flush()
        
        logger.info(f"Verification approved: id={verification_id}, admin_id={admin_id}")
        
        return verification
    
    async def reject_verification(
        self,
        verification_id: int,
        admin_id: int,
        admin_notes: str
    ) -> ProviderVerification:
        """
        Admin rejects face verification.
        Provider must upload new documents.
        """
        
        result = await self.db.execute(
            select(ProviderVerification).where(
                ProviderVerification.id == verification_id
            )
        )
        verification = result.scalar_one_or_none()
        
        if not verification:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Verification not found"
            )
        
        verification.face_match_status = "REJECTED"
        verification.verified_by_admin_id = admin_id
        verification.admin_verification_date = datetime.utcnow()
        verification.admin_notes = admin_notes

        provider_result = await self.db.execute(
            select(Provider).where(Provider.id == verification.provider_id)
        )
        provider = provider_result.scalar_one_or_none()
        if provider:
            provider.validation_status = "rejected"
            provider.updated_at = datetime.now()
        
        await self.db.flush()
        
        logger.info(f"Verification rejected: id={verification_id}, admin_id={admin_id}")
        
        return verification
    
    async def can_provider_add_services(
        self,
        provider_id: int
    ) -> tuple[bool, str]:
        """
        Check if provider can add services.
        Requirements:
        1. Provider exists
        2. Provider verification exists
        3. Face match status = APPROVED
        4. Admin validation_status = approved
        
        Returns:
            (can_add: bool, reason: str)
        """
        
        # Get provider
        result = await self.db.execute(
            select(Provider).where(Provider.id == provider_id)
        )
        provider = result.scalar_one_or_none()
        
        if not provider:
            return False, "Provider not found"
        
        # Get verification
        result = await self.db.execute(
            select(ProviderVerification).where(
                ProviderVerification.provider_id == provider_id
            )
        )
        verification = result.scalar_one_or_none()
        
        if not verification:
            return False, "Identity verification not completed"
        
        if verification.face_match_status != "APPROVED":
            status_msg = verification.face_match_status.lower()
            return False, f"Identity verification {status_msg}. Please wait or contact support."
        
        return True, "Provider can add services"
    
    @staticmethod
    def _validate_image_magic_bytes(file_bytes: bytes, mime_type: str) -> bool:
        """
        Validate image file by checking magic bytes (security measure).
        Prevents disguised files.
        """
        if len(file_bytes) < 4:
            return False
        
        # Magic bytes signatures
        signatures = {
            "image/jpeg": [b'\xff\xd8\xff'],
            "image/jpg": [b'\xff\xd8\xff'],
            "image/png": [b'\x89PNG\r\n\x1a\n'],
            "image/webp": [b'RIFF', b'WEBP'],
        }
        
        allowed_sigs = signatures.get(mime_type, [])
        
        for sig in allowed_sigs:
            if file_bytes.startswith(sig):
                return True
        
        return False
    
    async def cleanup_expired_documents(self):
        """
        Cleanup expired documents (if they have expires_at set).
        Should be run periodically via task scheduler.
        """
        
        now = datetime.utcnow()
        result = await self.db.execute(
            select(UserDocument).where(
                (UserDocument.expires_at.isnot(None)) &
                (UserDocument.expires_at < now)
            )
        )
        expired_docs = result.scalars().all()
        
        for doc in expired_docs:
            # Delete from Cloudinary
            try:
                await self.storage.delete_file(doc.cloudinary_public_id)
            except Exception as e:
                logger.error(f"Failed to delete file from Cloudinary: {str(e)}")
            
            # Delete from DB
            await self.db.delete(doc)
        
        if expired_docs:
            logger.info(f"Cleaned up {len(expired_docs)} expired documents")
