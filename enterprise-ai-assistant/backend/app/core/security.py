import os
import re
import time
import uuid
import base64
import hashlib
import secrets
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, Tuple, Set
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives import serialization
from app.core.config import settings


# ---------------------------------------------------------------------------
# 1. Password Policy & Breach Hook (Architecture §5.2)
# ---------------------------------------------------------------------------

def validate_password_policy(password: str) -> Tuple[bool, Optional[str]]:
    """
    Validates that a password satisfies the enterprise security policy:
    - Minimum 12 characters
    - At least one uppercase letter
    - At least one lowercase letter
    - At least one digit
    - At least one special symbol
    """
    if len(password) < settings.PASSWORD_MIN_LENGTH:
        return False, f"Password must be at least {settings.PASSWORD_MIN_LENGTH} characters long."
    if not re.search(r"[A-Z]", password):
        return False, "Password must contain at least one uppercase letter."
    if not re.search(r"[a-z]", password):
        return False, "Password must contain at least one lowercase letter."
    if not re.search(r"[0-9]", password):
        return False, "Password must contain at least one digit."
    if not re.search(r"[!@#$%^&*(),.?\":{}|<>]", password):
        return False, "Password must contain at least one special character."
    return True, None


def check_password_breach_hook(password: str, known_breached_hashes: Optional[Set[str]] = None) -> bool:
    """
    Hook interface for Have I Been Pwned / breach database verification.
    Computes SHA-1 hash of password and checks against known breached set.
    Returns True if breached (compromised), False if clean.
    """
    if not password:
        return True
    sha1_hash = hashlib.sha1(password.encode("utf-8")).hexdigest().upper()
    if known_breached_hashes and sha1_hash in known_breached_hashes:
        return True
    return False


# ---------------------------------------------------------------------------
# 2. OAuth 2.0 PKCE Support (Architecture §5.2)
# ---------------------------------------------------------------------------

def generate_pkce_pair() -> Dict[str, str]:
    """Generates a high-entropy PKCE code_verifier and its S256 code_challenge."""
    code_verifier = secrets.token_urlsafe(64)
    # S256: BASE64URL-ENCODE(SHA256(ASCII(code_verifier))) without padding
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return {
        "code_verifier": code_verifier,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256"
    }


def verify_pkce_challenge(code_verifier: str, code_challenge: str, method: str = "S256") -> bool:
    """Verifies that a code_verifier matches the code_challenge."""
    if method == "plain":
        return code_verifier == code_challenge
    elif method == "S256":
        digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
        computed_challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
        return secrets.compare_digest(computed_challenge, code_challenge)
    return False


# ---------------------------------------------------------------------------
# 3. RS256 JWT Token Management (Architecture §5.2: 15-min expiry)
# ---------------------------------------------------------------------------

class KeyManager:
    """Manages RSA keys for RS256 JWT signing and verification."""
    _private_pem: Optional[bytes] = None
    _public_pem: Optional[bytes] = None

    @classmethod
    def get_or_create_keypair(cls) -> Tuple[bytes, bytes]:
        if cls._private_pem is None or cls._public_pem is None:
            private_key = rsa.generate_private_key(
                public_exponent=65537,
                key_size=2048
            )
            cls._private_pem = private_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption()
            )
            cls._public_pem = private_key.public_key().public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo
            )
        return cls._private_pem, cls._public_pem


def create_rs256_access_token(
    payload: Dict[str, Any],
    expires_minutes: Optional[int] = None,
    private_key_pem: Optional[bytes] = None
) -> str:
    """
    Creates an RS256-signed JWT access token.
    Default expiry: 15 minutes (per Architecture §5.2).
    """
    to_encode = payload.copy()
    exp_minutes = expires_minutes if expires_minutes is not None else settings.ACCESS_TOKEN_EXPIRE_MINUTES
    expire = datetime.utcnow() + timedelta(minutes=exp_minutes)
    to_encode.update({
        "exp": expire,
        "iat": datetime.utcnow(),
        "jti": str(uuid.uuid4())
    })

    if private_key_pem is None:
        private_key_pem, _ = KeyManager.get_or_create_keypair()

    return jwt.encode(to_encode, private_key_pem, algorithm="RS256")


def decode_rs256_access_token(
    token: str,
    public_key_pem: Optional[bytes] = None
) -> Dict[str, Any]:
    """Decodes and validates an RS256-signed JWT access token."""
    if public_key_pem is None:
        _, public_key_pem = KeyManager.get_or_create_keypair()

    return jwt.decode(
        token,
        public_key_pem,
        algorithms=["RS256"],
        options={"require": ["exp", "iat"]}
    )


# ---------------------------------------------------------------------------
# 4. Refresh Token Rotation (Architecture §5.2)
# ---------------------------------------------------------------------------

class RefreshTokenStore:
    """In-memory / Redis-ready registry for active and rotated refresh tokens."""
    def __init__(self):
        # token -> metadata dict
        self._tokens: Dict[str, Dict[str, Any]] = {}
        # user_id -> set of active token strings
        self._user_tokens: Dict[str, Set[str]] = {}

    def create_refresh_token(
        self,
        user_id: str,
        client_id: Optional[str] = None,
        expires_days: Optional[int] = None
    ) -> str:
        token = f"rft_{secrets.token_urlsafe(48)}"
        exp_days = expires_days if expires_days is not None else settings.REFRESH_TOKEN_EXPIRE_DAYS
        expires_at = time.time() + (exp_days * 86400)

        self._tokens[token] = {
            "user_id": user_id,
            "client_id": client_id,
            "expires_at": expires_at,
            "created_at": time.time(),
            "is_revoked": False
        }

        if user_id not in self._user_tokens:
            self._user_tokens[user_id] = set()
        self._user_tokens[user_id].add(token)

        return token

    def rotate_refresh_token(
        self,
        old_token: str
    ) -> Tuple[str, str, Dict[str, Any]]:
        """
        Rotates an existing refresh token:
        1. Validates and revokes the old refresh token.
        2. Detects token reuse (potential theft).
        3. Issues a new access token (15-min expiry) and a new refresh token.
        """
        token_info = self._tokens.get(old_token)
        if not token_info:
            raise ValueError("Invalid refresh token.")

        if token_info["is_revoked"]:
            # Token reuse detected! Invalidate all tokens for this user as a security safeguard.
            self.revoke_all_user_tokens(token_info["user_id"])
            raise ValueError("Compromised refresh token reused. All user sessions invalidated.")

        if time.time() > token_info["expires_at"]:
            self.revoke_token(old_token)
            raise ValueError("Refresh token expired.")

        # Revoke old token
        token_info["is_revoked"] = True
        user_id = token_info["user_id"]
        client_id = token_info["client_id"]

        # Generate new token pair
        new_refresh_token = self.create_refresh_token(user_id=user_id, client_id=client_id)
        new_access_token = create_rs256_access_token({
            "sub": user_id,
            "client_id": client_id
        })

        return new_access_token, new_refresh_token, token_info

    def revoke_token(self, token: str) -> bool:
        if token in self._tokens:
            self._tokens[token]["is_revoked"] = True
            return True
        return False

    def revoke_all_user_tokens(self, user_id: str) -> None:
        tokens = self._user_tokens.get(user_id, set())
        for tok in tokens:
            if tok in self._tokens:
                self._tokens[tok]["is_revoked"] = True
        self._user_tokens[user_id] = set()


# Global refresh token store instance
refresh_token_store = RefreshTokenStore()


# ---------------------------------------------------------------------------
# 5. MFA Policy Configuration (Architecture §5.2)
# ---------------------------------------------------------------------------

class MFAConfig:
    """MFA configuration enforcing TOTP, SMS, and Hardware Keys for admin tiers."""
    SUPPORTED_METHODS = ["totp", "sms", "fido2_hardware_key"]

    @classmethod
    def is_mfa_required(cls, role: str) -> bool:
        """Enforces MFA for admin roles (Super Admin, Client Admin) per Architecture §5.2."""
        if not settings.MFA_ENFORCE_ADMIN:
            return False
        return role in ["super_admin", "client_admin", "admin"]
