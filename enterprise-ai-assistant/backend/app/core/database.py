from typing import Optional
from sqlalchemy import create_engine, text
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from app.core.config import settings

# Adjust sqlite database connections to allow multi-threaded access (for development fallback)
connect_args = {}
if settings.DATABASE_URL.startswith("sqlite"):
    connect_args = {"check_same_thread": False}

engine = create_engine(
    settings.DATABASE_URL,
    connect_args=connect_args
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def set_tenant_context(db, client_id: Optional[str] = None, role: Optional[str] = None):
    """
    Layer 3: Database Level RLS context helper (Architecture §5.3 Layer 3).
    Sets PostgreSQL session configuration variables for Row Level Security policies.
    Gracefully no-ops on SQLite fallback environments.
    """
    if db.bind and db.bind.dialect.name == "postgresql":
        if client_id:
            db.execute(text("SET LOCAL app.current_client_id = :cid"), {"cid": client_id})
        if role:
            db.execute(text("SET LOCAL app.current_user_role = :role"), {"role": role})
