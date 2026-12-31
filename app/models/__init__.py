"""All SQLAlchemy models are imported here so Alembic sees them."""

from app.models.admin import AdminAction, AdminLoginChallenge
from app.models.auth import (
    AuthSession,
    AuthToken,
    GoogleClaim,
    IpBan,
    OAuthFlow,
    RateLimit,
    TelegramLinkConfirm,
    TelegramSignin,
)
from app.models.catalog import Category, Specialty, SpecialtySynonym
from app.models.chat import ChatMessage, ChatThread
from app.models.complaint import Complaint
from app.models.imports import (
    DataRemovalRequest,
    ImportBatch,
    ImportBlocklist,
    ImportRow,
    ProfileClaim,
)
from app.models.jobs import Job, NotificationPref
from app.models.master import MasterArea, MasterProfile, MasterService, MasterSpecialty
from app.models.place import City, District
from app.models.portfolio import PortfolioCollection, PortfolioPhoto
from app.models.request import (
    JobRequest,
    JobResponse,
    RequestDraft,
    RequestPhoto,
    RequestSpecialty,
)
from app.models.review import Review
from app.models.search import MasterSearch, PlaceSynonym
from app.models.support import SupportMessage, SupportThread
from app.models.user import User

__all__ = [
    "AdminAction",
    "AdminLoginChallenge",
    "AuthSession",
    "AuthToken",
    "Category",
    "ChatMessage",
    "ChatThread",
    "City",
    "Complaint",
    "DataRemovalRequest",
    "District",
    "GoogleClaim",
    "ImportBatch",
    "ImportBlocklist",
    "ImportRow",
    "IpBan",
    "Job",
    "JobRequest",
    "JobResponse",
    "MasterArea",
    "MasterProfile",
    "MasterSearch",
    "MasterService",
    "MasterSpecialty",
    "NotificationPref",
    "OAuthFlow",
    "PlaceSynonym",
    "PortfolioCollection",
    "PortfolioPhoto",
    "ProfileClaim",
    "RateLimit",
    "RequestDraft",
    "RequestPhoto",
    "RequestSpecialty",
    "Review",
    "Specialty",
    "SpecialtySynonym",
    "SupportMessage",
    "SupportThread",
    "TelegramLinkConfirm",
    "TelegramSignin",
    "User",
]
