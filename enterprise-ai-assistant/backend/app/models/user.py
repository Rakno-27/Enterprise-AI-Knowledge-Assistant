from enum import Enum
from sqlalchemy import Column, String, DateTime, ForeignKey
from datetime import datetime
from app.core.database import Base


class UserRole(str, Enum):
    """The 7 canonical enterprise roles specified in architecture.md §5.1."""
    SUPER_ADMIN = "super_admin"
    CLIENT_ADMIN = "client_admin"
    KNOWLEDGE_MANAGER = "knowledge_manager"
    POWER_USER = "power_user"
    STANDARD_USER = "standard_user"
    READ_ONLY = "read_only"
    NEW_JOINER = "new_joiner"


class UserDB(Base):
    __tablename__ = "users"

    id = Column(String, primary_key=True, index=True)  # supports Auth0 user ID strings
    client_id = Column(String, ForeignKey("clients.id", ondelete="CASCADE"), nullable=True, index=True)
    email = Column(String, unique=True, index=True, nullable=True)
    role = Column(String(50), nullable=False, default=UserRole.STANDARD_USER.value, server_default=UserRole.STANDARD_USER.value)
    created_at = Column(DateTime, default=datetime.utcnow)
