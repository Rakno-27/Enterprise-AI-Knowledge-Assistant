from typing import Optional
from datetime import datetime
from pydantic import BaseModel, ConfigDict
from app.models.user import UserRole


class UserBase(BaseModel):
    email: Optional[str] = None
    role: UserRole = UserRole.STANDARD_USER
    client_id: Optional[str] = None


class UserCreate(UserBase):
    id: str


class UserResponse(UserBase):
    id: str
    created_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)
