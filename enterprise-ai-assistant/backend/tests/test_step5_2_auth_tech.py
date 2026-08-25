import os
import sys
import time
import pytest

# Add backend to sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from app.core.config import settings
from app.core.security import (
    validate_password_policy,
    check_password_breach_hook,
    generate_pkce_pair,
    verify_pkce_challenge,
    create_rs256_access_token,
    decode_rs256_access_token,
    RefreshTokenStore,
    MFAConfig
)
from app.core.session import SessionManager


# ---------------------------------------------------------------------------
# 1. Password Policy & Complexity Tests
# ---------------------------------------------------------------------------

def test_password_policy_minimum_12_chars_and_complexity():
    """Verify that passwords must have at least 12 chars, upper, lower, digit, and symbol."""
    # Too short (< 12 chars)
    valid, err = validate_password_policy("Ab1!short")
    assert not valid
    assert "at least 12 characters" in err

    # Missing uppercase
    valid, err = validate_password_policy("nouppercase123!@#")
    assert not valid
    assert "uppercase" in err

    # Missing lowercase
    valid, err = validate_password_policy("NOLOWERCASE123!@#")
    assert not valid
    assert "lowercase" in err

    # Missing digit
    valid, err = validate_password_policy("NoDigitsAtAll!@#$")
    assert not valid
    assert "digit" in err

    # Missing special symbol
    valid, err = validate_password_policy("NoSymbolsInPassword12345")
    assert not valid
    assert "special character" in err

    # Valid strong enterprise password
    valid, err = validate_password_policy("EnterpriseSec#2026!")
    assert valid
    assert err is None


def test_password_breach_check_hook():
    """Verify that the breach check hook catches known breached password hashes."""
    # Hash of "password" is 5BAA61E4C9B93F3F0682250B6CF8331B7EE68FD8
    known_breaches = {"5BAA61E4C9B93F3F0682250B6CF8331B7EE68FD8"}
    assert check_password_breach_hook("password", known_breaches) is True
    assert check_password_breach_hook("SafeUncompromisedPassword!2026", known_breaches) is False


# ---------------------------------------------------------------------------
# 2. PKCE Verification Tests
# ---------------------------------------------------------------------------

def test_pkce_generation_and_verification():
    """Verify OAuth 2.0 PKCE challenge generation and validation."""
    pkce = generate_pkce_pair()
    assert len(pkce["code_verifier"]) >= 43
    assert len(pkce["code_challenge"]) > 0
    assert pkce["code_challenge_method"] == "S256"

    # Genuine verification succeeds
    assert verify_pkce_challenge(pkce["code_verifier"], pkce["code_challenge"], "S256") is True

    # Tampered verifier fails
    assert verify_pkce_challenge("tampered_verifier_string_1234567890", pkce["code_challenge"], "S256") is False


# ---------------------------------------------------------------------------
# 3. RS256 JWT & 15-Minute Expiry Tests
# ---------------------------------------------------------------------------

def test_rs256_jwt_token_15_min_expiry():
    """Verify RS256 JWT access tokens enforce 15-minute default expiration."""
    payload = {"sub": "usr_test_123", "client_id": "client_acme"}
    token = create_rs256_access_token(payload)

    decoded = decode_rs256_access_token(token)
    assert decoded["sub"] == "usr_test_123"
    assert decoded["client_id"] == "client_acme"
    assert "exp" in decoded
    assert "iat" in decoded

    # Expiry must be exactly 15 minutes (900 seconds) from issue time (+/- 5s buffer)
    diff = decoded["exp"] - decoded["iat"]
    assert 895 <= diff <= 905


# ---------------------------------------------------------------------------
# 4. Refresh Token Rotation Tests
# ---------------------------------------------------------------------------

def test_refresh_token_rotation_and_reuse_detection():
    """Verify refresh token rotation and token reuse detection."""
    store = RefreshTokenStore()
    user_id = "usr_rotate_test"

    # 1. Create initial refresh token
    rft_1 = store.create_refresh_token(user_id=user_id, client_id="client_demo")
    assert rft_1.startswith("rft_")

    # 2. Rotate token
    new_access_token, rft_2, info = store.rotate_refresh_token(rft_1)
    assert new_access_token is not None
    assert rft_2 != rft_1
    assert info["user_id"] == user_id

    # 3. Old token rft_1 is now revoked — attempting reuse should raise error and invalidate user sessions
    with pytest.raises(ValueError, match="Compromised refresh token reused"):
        store.rotate_refresh_token(rft_1)

    # 4. rft_2 was invalidated as a consequence of the reuse detection
    assert store._tokens[rft_2]["is_revoked"] is True


# ---------------------------------------------------------------------------
# 5. Session Management & Force Invalidation Tests
# ---------------------------------------------------------------------------

def test_session_manager_create_touch_and_force_invalidation():
    """Verify session manager supports creation, touch, and instant force-invalidation."""
    mgr = SessionManager()
    user_id = "usr_sess_test"

    # Create two sessions for user (e.g. laptop and phone)
    s1 = mgr.create_session(user_id=user_id, client_id="client_1")
    s2 = mgr.create_session(user_id=user_id, client_id="client_1")

    assert mgr.get_session(s1) is not None
    assert mgr.get_session(s2) is not None
    assert len(mgr.list_user_sessions(user_id)) == 2

    # Touch session extends expiration
    assert mgr.touch_session(s1) is True

    # Invalidate all user sessions (admin forced logout)
    invalidated_count = mgr.invalidate_all_user_sessions(user_id)
    assert invalidated_count == 2

    # Both sessions are now invalid
    assert mgr.get_session(s1) is None
    assert mgr.get_session(s2) is None
    assert len(mgr.list_user_sessions(user_id)) == 0


# ---------------------------------------------------------------------------
# 6. MFA Configuration Tests
# ---------------------------------------------------------------------------

def test_mfa_configuration_admin_enforcement():
    """Verify MFA is enforced for admin roles and optional for others."""
    assert MFAConfig.is_mfa_required("super_admin") is True
    assert MFAConfig.is_mfa_required("client_admin") is True
    assert MFAConfig.is_mfa_required("standard_user") is False
    assert MFAConfig.is_mfa_required("read_only") is False
