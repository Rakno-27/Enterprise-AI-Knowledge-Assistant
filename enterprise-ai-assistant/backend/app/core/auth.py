import jwt
import httpx
import time
from fastapi import Depends, HTTPException, Header, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
from typing import List, Optional, Dict, Any
from app.core.config import settings
from app.models.user import UserRole
from app.core.security import decode_rs256_access_token


# ---------------------------------------------------------------------------
# RBAC Role-to-Permissions Mapping (Architecture §5.1 & §5.3)
# ---------------------------------------------------------------------------

ROLE_PERMISSIONS_MAP: Dict[str, List[str]] = {
    UserRole.SUPER_ADMIN.value: ["*"],
    UserRole.CLIENT_ADMIN.value: [
        "manage:users", "upload:docs", "delete:docs", "view:analytics", "search:docs", "chat:interact"
    ],
    UserRole.KNOWLEDGE_MANAGER.value: [
        "upload:docs", "delete:docs", "tag:docs", "manage:glossary", "search:docs", "chat:interact"
    ],
    UserRole.POWER_USER.value: [
        "search:docs", "export:docs", "view:sources", "chat:interact"
    ],
    UserRole.STANDARD_USER.value: [
        "search:docs", "chat:interact"
    ],
    UserRole.READ_ONLY.value: [
        "view:search", "chat:interact"
    ],
    UserRole.NEW_JOINER.value: [
        "guided:onboarding", "search:limited", "chat:interact"
    ],
    # Legacy / backward-compatible aliases
    "admin": [
        "manage:users", "upload:docs", "delete:docs", "view:analytics", "search:docs", "chat:interact"
    ],
    "user": [
        "search:docs", "chat:interact"
    ],
}


def get_permissions_for_roles(roles: List[str]) -> List[str]:
    """Resolves all permissions for a given list of user roles."""
    perms = set()
    for r in roles:
        perms.update(ROLE_PERMISSIONS_MAP.get(r, []))
    return sorted(list(perms))


class JWKSCache:
    _keys: Dict[str, Any] = {}
    _last_fetched: float = 0.0

    @classmethod
    async def get_keys(cls) -> Dict[str, Any]:
        # Cache public keys for 1 hour to prevent flooding Auth0 endpoints
        if not cls._keys or (time.time() - cls._last_fetched) > 3600:
            try:
                url = f"https://{settings.AUTH0_DOMAIN}/.well-known/jwks.json"
                async with httpx.AsyncClient() as client:
                    response = await client.get(url)
                    response.raise_for_status()
                    cls._keys = response.json()
                    cls._last_fetched = time.time()
            except Exception as e:
                print(f"[Auth] Failed to fetch JWKS keys from Auth0: {e}")
        return cls._keys


class UserClaims(BaseModel):
    sub: str
    email: Optional[str] = None
    client_id: Optional[str] = None
    roles: List[str] = []
    permissions: List[str] = []


security_scheme = HTTPBearer(auto_error=False)


async def get_current_user(
    token: Optional[HTTPAuthorizationCredentials] = Depends(security_scheme),
    x_user_sub: Optional[str] = Header(None, alias="X-User-Sub"),
    x_user_role: Optional[str] = Header(None, alias="X-User-Role"),
    x_user_client_id: Optional[str] = Header(None, alias="X-User-Client-Id"),
    x_user_permissions: Optional[str] = Header(None, alias="X-User-Permissions")
) -> UserClaims:
    """
    Layer 1 & 2 Authentication Resolver (Architecture §5.3):
    1. Reads Kong Gateway-forwarded identity headers (Layer 1) if present.
    2. Fallback to Local Bypass mode (for test/local environments).
    3. Verifies RS256 / Auth0 JWT token.
    """
    # 1. Kong API Gateway Header Ingestion (Layer 1)
    if x_user_sub:
        roles = [r.strip() for r in x_user_role.split(",")] if x_user_role else [UserRole.STANDARD_USER.value]
        permissions = [p.strip() for p in x_user_permissions.split(",")] if x_user_permissions else get_permissions_for_roles(roles)
        return UserClaims(
            sub=x_user_sub,
            client_id=x_user_client_id or settings.DEFAULT_CLIENT_ID,
            roles=roles,
            permissions=permissions
        )

    # 2. Local Bypass Mode (For local development/testing)
    if settings.BYPASS_AUTH:
        if not token:
            # Return default user if no authorization header present and bypass is active
            roles = ["user", UserRole.STANDARD_USER.value]
            return UserClaims(
                sub="mock|user",
                email="user@enterprise.com",
                client_id=settings.DEFAULT_CLIENT_ID,
                roles=roles,
                permissions=get_permissions_for_roles(roles)
            )
        
        cred = token.credentials.strip()
        if cred == "mock_admin":
            roles = ["admin", UserRole.CLIENT_ADMIN.value]
            return UserClaims(
                sub="mock|admin",
                email="admin@enterprise.com",
                client_id=settings.DEFAULT_CLIENT_ID,
                roles=roles,
                permissions=get_permissions_for_roles(roles)
            )
        elif cred in ["mock_user", "mock_token", "true", ""]:
            roles = ["user", UserRole.STANDARD_USER.value]
            return UserClaims(
                sub="mock|user",
                email="user@enterprise.com",
                client_id=settings.DEFAULT_CLIENT_ID,
                roles=roles,
                permissions=get_permissions_for_roles(roles)
            )

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authentication credentials"
        )

    token_str = token.credentials

    # 3. RS256 JWT Token Verification (Architecture §5.2 & §5.3)
    try:
        payload = decode_rs256_access_token(token_str)
        roles = payload.get("roles", [UserRole.STANDARD_USER.value])
        if isinstance(roles, str):
            roles = [roles]
        permissions = payload.get("permissions", get_permissions_for_roles(roles))
        return UserClaims(
            sub=payload.get("sub", ""),
            email=payload.get("email"),
            client_id=payload.get("client_id", settings.DEFAULT_CLIENT_ID),
            roles=roles,
            permissions=permissions
        )
    except Exception:
        # Fall through to check Auth0 if configured
        pass

    # 4. Auth0 Verification
    if settings.AUTH0_DOMAIN:
        try:
            jwks = await JWKSCache.get_keys()
            unverified_header = jwt.get_unverified_header(token_str)
            
            rsa_key = {}
            for key in jwks.get("keys", []):
                if key["kid"] == unverified_header["kid"]:
                    rsa_key = {
                        "kty": key["kty"],
                        "kid": key["kid"],
                        "use": key["use"],
                        "n": key["n"],
                        "e": key["e"]
                    }
                    break
            
            if not rsa_key:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid token header: signing key not found"
                )

            from jwt.algorithms import RSAAlgorithm
            public_key = RSAAlgorithm.from_jwk(rsa_key)

            payload = jwt.decode(
                token_str,
                public_key,
                algorithms=settings.AUTH0_ALGORITHMS,
                audience=settings.AUTH0_AUDIENCE,
                issuer=f"https://{settings.AUTH0_DOMAIN}/"
            )

            # Extract custom claims and default scopes
            roles = payload.get("https://enterprise-assistant.com/roles", [])
            if not roles:
                roles = payload.get("roles", [UserRole.STANDARD_USER.value])
            if isinstance(roles, str):
                roles = [roles]

            permissions = payload.get("permissions", get_permissions_for_roles(roles))

            return UserClaims(
                sub=payload.get("sub", ""),
                email=payload.get("email"),
                client_id=payload.get("client_id", settings.DEFAULT_CLIENT_ID),
                roles=roles,
                permissions=permissions
            )
        except jwt.ExpiredSignatureError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token has expired"
            )
        except jwt.InvalidTokenError as e:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Invalid token: {e}"
            )
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Authentication failed: {e}"
            )
    else:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token"
        )


class RequireRole:
    """FastAPI dependency to enforce RBAC roles (Architecture §5.3 Layer 2)."""
    def __init__(self, allowed_roles: List[str]):
        self.allowed_roles = allowed_roles

    def __call__(self, user: UserClaims = Depends(get_current_user)) -> UserClaims:
        # Super admin gets bypass access
        if UserRole.SUPER_ADMIN.value in user.roles or "*" in user.permissions:
            return user
            
        # Check allowed roles or legacy admin mapping
        for role in self.allowed_roles:
            if role in user.roles:
                return user
            if role == "admin" and ("client_admin" in user.roles or "knowledge_manager" in user.roles):
                return user

        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Access forbidden: requires one of the following roles: {', '.join(self.allowed_roles)}"
        )


class RequirePermission:
    """FastAPI dependency to enforce RBAC permissions (Architecture §5.3 Layer 2)."""
    def __init__(self, required_permission: str):
        self.required_permission = required_permission

    def __call__(self, user: UserClaims = Depends(get_current_user)) -> UserClaims:
        # Super admin / wildcard bypass
        if "*" in user.permissions or UserRole.SUPER_ADMIN.value in user.roles:
            return user

        # Direct or role-derived permission check
        if self.required_permission in user.permissions:
            return user

        for r in user.roles:
            role_perms = ROLE_PERMISSIONS_MAP.get(r, [])
            if "*" in role_perms or self.required_permission in role_perms:
                return user

        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Access forbidden: missing required permission '{self.required_permission}'"
        )
