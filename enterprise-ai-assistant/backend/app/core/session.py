import time
import secrets
from typing import Dict, Any, Optional, List, Set
from app.core.config import settings


class SessionManager:
    """
    Session management interface designed for Redis-backed cluster sessions (Architecture §5.2).
    Includes in-memory fallback for local development and test execution.
    Supports instant forced invalidation of all user sessions by administrators.
    """
    def __init__(self, redis_url: Optional[str] = None):
        self.redis_url = redis_url or settings.REDIS_URL
        # In-memory storage for active sessions
        self._sessions: Dict[str, Dict[str, Any]] = {}
        # Mapping: user_id -> Set[session_id]
        self._user_sessions: Dict[str, Set[str]] = {}

    def create_session(
        self,
        user_id: str,
        client_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        ttl_seconds: int = 86400
    ) -> str:
        """Creates and stores a new user session."""
        session_id = f"sess_{secrets.token_urlsafe(32)}"
        now = time.time()
        session_record = {
            "session_id": session_id,
            "user_id": user_id,
            "client_id": client_id,
            "created_at": now,
            "last_active": now,
            "expires_at": now + ttl_seconds,
            "metadata": metadata or {},
            "is_valid": True
        }

        self._sessions[session_id] = session_record

        if user_id not in self._user_sessions:
            self._user_sessions[user_id] = set()
        self._user_sessions[user_id].add(session_id)

        return session_id

    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Retrieves an active, valid session."""
        session = self._sessions.get(session_id)
        if not session or not session.get("is_valid"):
            return None

        if time.time() > session["expires_at"]:
            self.invalidate_session(session_id)
            return None

        return session

    def touch_session(self, session_id: str, extend_seconds: int = 86400) -> bool:
        """Updates last_active and extends session expiration."""
        session = self.get_session(session_id)
        if not session:
            return False

        now = time.time()
        session["last_active"] = now
        session["expires_at"] = now + extend_seconds
        return True

    def invalidate_session(self, session_id: str) -> bool:
        """Invalidates a single session."""
        session = self._sessions.get(session_id)
        if session:
            session["is_valid"] = False
            user_id = session.get("user_id")
            if user_id and user_id in self._user_sessions:
                self._user_sessions[user_id].discard(session_id)
            return True
        return False

    def invalidate_all_user_sessions(self, user_id: str) -> int:
        """
        Instantly invalidates all sessions for a user (Architecture §5.2).
        Used when an administrator triggers forced logout or on security breach.
        """
        session_ids = self._user_sessions.get(user_id, set()).copy()
        count = 0
        for sid in session_ids:
            if self.invalidate_session(sid):
                count += 1
        self._user_sessions[user_id] = set()
        return count

    def list_user_sessions(self, user_id: str) -> List[Dict[str, Any]]:
        """Returns all active sessions for a user."""
        active = []
        session_ids = self._user_sessions.get(user_id, set()).copy()
        for sid in session_ids:
            sess = self.get_session(sid)
            if sess:
                active.append(sess)
        return active


# Global session manager instance
session_manager = SessionManager()
