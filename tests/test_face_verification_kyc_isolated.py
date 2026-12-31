"""Isolated KYC verification tests; no production DB or external services."""

import ast
import importlib.util
import sys
import types
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from sqlalchemy import Column, DateTime, ForeignKey, Integer, Numeric, String, UniqueConstraint
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import declarative_base

ROOT = Path(__file__).resolve().parents[1]
Base = declarative_base()


class HTTPException(Exception):
    def __init__(self, status_code, detail):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


http_status = types.SimpleNamespace(
    HTTP_400_BAD_REQUEST=400,
    HTTP_404_NOT_FOUND=404,
    HTTP_500_INTERNAL_SERVER_ERROR=500,
    HTTP_503_SERVICE_UNAVAILABLE=503,
)


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)


class Provider(Base):
    __tablename__ = "providers"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    selfie_url = Column(String, nullable=True)
    identity_document_url = Column(String, nullable=True)
    validation_status = Column(String, nullable=True)
    updated_at = Column(DateTime, nullable=True)


class UserDocument(Base):
    __tablename__ = "user_documents"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    document_type = Column(String, nullable=False)
    cloudinary_url = Column(String, nullable=False)
    cloudinary_public_id = Column(String, nullable=True)


class ProviderVerification(Base):
    __tablename__ = "provider_verification"
    __table_args__ = (UniqueConstraint("provider_id"),)
    id = Column(Integer, primary_key=True)
    provider_id = Column(Integer, ForeignKey("providers.id"), nullable=False)
    selfie_document_id = Column(Integer, ForeignKey("user_documents.id"), nullable=False)
    id_document_id = Column(Integer, ForeignKey("user_documents.id"), nullable=False)
    face_match_status = Column(String, nullable=False, default="PENDING")
    face_match_score = Column(Numeric(5, 2), nullable=True)
    verified_by_admin_id = Column(Integer, nullable=True)
    admin_verification_date = Column(DateTime, nullable=True)
    admin_notes = Column(String, nullable=True)
    updated_at = Column(DateTime, nullable=True)


def module(name, **values):
    result = types.ModuleType(name)
    result.__dict__.update(values)
    return result


def load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    result = importlib.util.module_from_spec(spec)
    sys.modules[name] = result
    spec.loader.exec_module(result)
    return result


with patch.dict(sys.modules, {
    "fastapi": module(
        "fastapi",
        HTTPException=HTTPException,
        status=http_status,
    ),
    "app.core.database": module("app.core.database", Base=Base),
    "app.models": module(
        "app.models",
        UserDocument=UserDocument,
        ProviderVerification=ProviderVerification,
        Provider=Provider,
        User=User,
    ),
    "app.schemas.document": module(
        "app.schemas.document",
        UserDocumentCreate=object,
        ProviderVerificationCreate=object,
        ProviderVerificationUpdate=object,
    ),
    "app.infra.storage": module("app.infra.storage", get_storage=lambda: object()),
}):
    DOCUMENT_SERVICE_MODULE = load(
        "kyc_isolated_document_service",
        "app/modules/documents/service.py",
    )


class IsolatedFaceVerificationKyc(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.db = self.sessions()
        self.db.add_all([User(id=1), User(id=2), Provider(id=20, user_id=1)])
        self.db.add_all([
            UserDocument(
                id=101,
                user_id=1,
                document_type="SELFIE",
                cloudinary_url="https://example.invalid/selfie",
            ),
            UserDocument(
                id=102,
                user_id=1,
                document_type="IDENTITY_DOCUMENT",
                cloudinary_url="https://example.invalid/id",
            ),
            UserDocument(
                id=201,
                user_id=2,
                document_type="IDENTITY_DOCUMENT",
                cloudinary_url="https://example.invalid/other-id",
            ),
        ])
        await self.db.commit()
        self.service = DOCUMENT_SERVICE_MODULE.DocumentService(self.db)

    async def asyncTearDown(self):
        await self.db.close()
        await self.engine.dispose()

    async def test_document_lookup_is_scoped_to_owner(self):
        own = await self.service.get_document_for_user(101, 1)
        foreign = await self.service.get_document_for_user(201, 1)

        self.assertEqual(own.id, 101)
        self.assertIsNone(foreign)

    async def test_foreign_document_is_rejected_before_existing_verification_is_deleted(self):
        existing = ProviderVerification(
            id=301,
            provider_id=20,
            selfie_document_id=101,
            id_document_id=102,
            face_match_status="REJECTED",
        )
        self.db.add(existing)
        await self.db.commit()

        with self.assertRaises(HTTPException) as raised:
            await self.service.initiate_face_verification(
                provider_id=20,
                user_id=1,
                selfie_document_id=101,
                id_document_id=201,
            )

        self.assertEqual(raised.exception.status_code, 404)
        persisted = await self.db.get(ProviderVerification, 301)
        self.assertIsNotNone(persisted)
        self.assertEqual(persisted.face_match_status, "REJECTED")

    async def test_document_roles_are_checked(self):
        with self.assertRaises(HTTPException) as raised:
            await self.service.initiate_face_verification(
                provider_id=20,
                user_id=1,
                selfie_document_id=102,
                id_document_id=101,
            )

        self.assertEqual(raised.exception.status_code, 404)

    async def test_valid_owned_documents_start_pending_verification(self):
        self.service._enqueue_face_verification_job = AsyncMock()

        verification = await self.service.initiate_face_verification(
            provider_id=20,
            user_id=1,
            selfie_document_id=101,
            id_document_id=102,
        )

        self.assertEqual(verification.face_match_status, "PENDING")
        self.service._enqueue_face_verification_job.assert_not_awaited()

    async def test_face_result_comes_from_matcher_and_error_does_not_approve(self):
        update_status = AsyncMock()
        self.service._update_verification_status = update_status
        matcher = type("Matcher", (), {
            "compare_faces": AsyncMock(return_value=(True, Decimal("91.25"), {}))
        })

        with patch.dict(sys.modules, {"app.services.face_matching": module(
            "app.services.face_matching",
            FaceMatchingService=matcher,
        )}):
            await self.service._process_face_verification_sync(1, 20, "selfie-url", "id-url")

        update_status.assert_awaited_once_with(
            verification_id=1,
            provider_id=20,
            is_match=True,
            confidence_score=Decimal("91.25"),
            metadata={},
        )

        update_status.reset_mock()
        matcher.compare_faces = AsyncMock(return_value=(False, Decimal("0.00"), {
            "error_type": "ProviderUnavailable"
        }))
        with patch.dict(sys.modules, {"app.services.face_matching": module(
            "app.services.face_matching",
            FaceMatchingService=matcher,
        )}):
            await self.service._process_face_verification_sync(2, 20, "selfie-url", "id-url")

        update_status.assert_not_awaited()

    async def test_positive_match_waits_for_admin_and_admin_approval_enables_provider(self):
        provider = await self.db.get(Provider, 20)
        provider.validation_status = "pending"
        verification = ProviderVerification(
            id=302,
            provider_id=20,
            selfie_document_id=101,
            id_document_id=102,
            face_match_status="PROCESSING",
        )
        self.db.add(verification)
        await self.db.commit()

        await self.service._update_verification_status(
            verification_id=302,
            provider_id=20,
            is_match=True,
            confidence_score=Decimal("93.50"),
            metadata={"model_used": "test"},
        )

        verification = await self.db.get(ProviderVerification, 302)
        provider = await self.db.get(Provider, 20)
        self.assertEqual(verification.face_match_status, "PENDING")
        self.assertEqual(provider.validation_status, "pending")

        await self.service.approve_verification(302, admin_id=999, admin_notes="reviewed")
        await self.db.commit()
        self.assertEqual(verification.face_match_status, "APPROVED")
        self.assertEqual(provider.validation_status, "approved")

    async def test_confirmed_non_match_rejects_verification(self):
        provider = await self.db.get(Provider, 20)
        provider.validation_status = "pending"
        verification = ProviderVerification(
            id=303,
            provider_id=20,
            selfie_document_id=101,
            id_document_id=102,
            face_match_status="PROCESSING",
        )
        self.db.add(verification)
        await self.db.commit()

        await self.service._update_verification_status(
            verification_id=303,
            provider_id=20,
            is_match=False,
            confidence_score=Decimal("32.00"),
            metadata={"model_used": "test"},
        )

        verification = await self.db.get(ProviderVerification, 303)
        provider = await self.db.get(Provider, 20)
        self.assertEqual(verification.face_match_status, "REJECTED")
        self.assertEqual(provider.validation_status, "rejected")


class IsolatedKycPause(unittest.TestCase):
    def test_document_types_are_paused_but_portfolio_is_not(self):
        tree = ast.parse((ROOT / "app/modules/documents/endpoints.py").read_text())
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name in {"reject_paused_identity_verification", "reject_paused_identity_document"}]
        namespace = {"HTTPException": HTTPException, "status": http_status}
        exec(compile(ast.Module(body=functions, type_ignores=[]), "<kyc-pause>", "exec"), namespace)

        for document_type in ("SELFIE", " identity_document ", "background_check"):
            with self.subTest(document_type=document_type):
                with self.assertRaises(HTTPException) as raised:
                    namespace["reject_paused_identity_document"](document_type)
                self.assertEqual(raised.exception.status_code, 503)
        self.assertIsNone(namespace["reject_paused_identity_document"]("PORTFOLIO"))

    def test_kyc_routes_call_the_pause_guard_before_processing(self):
        tree = ast.parse((ROOT / "app/modules/documents/endpoints.py").read_text())
        expected = {
            "generate_upload_signature": "reject_paused_identity_document",
            "extract_run": "reject_paused_identity_verification",
            "upload_document_signed": "reject_paused_identity_document",
            "save_document_reference": "reject_paused_identity_document",
            "initiate_face_verification": "reject_paused_identity_verification",
            "get_face_preview": "reject_paused_identity_verification",
        }
        for node in tree.body:
            if isinstance(node, ast.AsyncFunctionDef) and node.name in expected:
                body = node.body[1:] if ast.get_docstring(node) else node.body
                with self.subTest(route=node.name):
                    if isinstance(body[0], ast.Delete):
                        body = body[1:]
                    first = body[0].body[0] if isinstance(body[0], ast.Try) else body[0]
                    self.assertIsInstance(first, ast.Expr)
                    self.assertIsInstance(first.value, ast.Call)
                    self.assertEqual(first.value.func.id, expected.pop(node.name))
        self.assertEqual(expected, {})

    def test_legacy_identity_endpoint_rejects_before_accessing_storage(self):
        tree = ast.parse((ROOT / "app/api/v1/endpoints/providers.py").read_text())
        endpoints = {
            node.name: node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name in {"validate_identity", "validate_identity_me"}
        }
        self.assertEqual(set(endpoints), {"validate_identity", "validate_identity_me"})

        for endpoint_name, node in endpoints.items():
            first = node.body[1] if ast.get_docstring(node) else node.body[0]
            with self.subTest(endpoint=endpoint_name):
                self.assertIsInstance(first, ast.Raise)
                self.assertEqual(first.exc.func.id, "HTTPException")
                status_code = next(k.value for k in first.exc.keywords if k.arg == "status_code")
                if isinstance(status_code, ast.Constant):
                    self.assertEqual(status_code.value, 503)
                else:
                    self.assertEqual(status_code.attr, "HTTP_503_SERVICE_UNAVAILABLE")


if __name__ == "__main__":
    unittest.main()