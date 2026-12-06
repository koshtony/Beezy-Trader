"""Passkeys (WebAuthn): add one to an account, and sign in with it.

The site is the "relying party": its id is the host name the browser sees (localhost in development; a
passkey can't be tied to an IP address such as 127.0.0.1). Passkeys are discoverable, so signing in needs
no email address: the browser offers the passkeys it holds for this site.
"""

import json

from django.utils import timezone
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from .models import Passkey
from .services import profile_of

RP_NAME = "Beezy Markets"
REGISTER_KEY, LOGIN_KEY = "passkey-register-challenge", "passkey-login-challenge"


class PasskeyError(Exception):
    pass


def rp_id(request) -> str:
    return request.get_host().split(":")[0]


def origin(request) -> str:
    return f"{request.scheme}://{request.get_host()}"


def registration_options(request, user) -> str:
    opts = generate_registration_options(
        rp_id=rp_id(request),
        rp_name=RP_NAME,
        user_id=bytes.fromhex(profile_of(user).webauthn_id),
        user_name=user.email,
        user_display_name=user.first_name or user.email,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED, user_verification=UserVerificationRequirement.PREFERRED),
        exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(p.credential_id))
                             for p in user.passkeys.all()],
    )
    request.session[REGISTER_KEY] = bytes_to_base64url(opts.challenge)
    return options_to_json(opts)


MAX_PASSKEYS = 10


def register(request, user, credential: dict, name: str = "") -> Passkey:
    if user.passkeys.count() >= MAX_PASSKEYS:
        raise PasskeyError(f"You can add up to {MAX_PASSKEYS} passkeys. Remove one first.")
    challenge = request.session.pop(REGISTER_KEY, None)
    if not challenge:
        raise PasskeyError("That took too long. Try again.")
    try:
        v = verify_registration_response(credential=credential, expected_challenge=base64url_to_bytes(challenge),
                                         expected_rp_id=rp_id(request), expected_origin=origin(request))
    except Exception as exc:  # the library raises several types for a bad or tampered response
        raise PasskeyError("The passkey couldn't be verified. Try again.") from exc
    transports = (credential.get("response") or {}).get("transports") or []
    return Passkey.objects.create(
        user=user, credential_id=bytes_to_base64url(v.credential_id), public_key=v.credential_public_key,
        sign_count=v.sign_count, name=(name or "").strip()[:60] or f"Passkey {user.passkeys.count() + 1}",
        transports=[t for t in transports if isinstance(t, str)][:8],
    )


def login_options(request) -> str:
    opts = generate_authentication_options(rp_id=rp_id(request), user_verification=UserVerificationRequirement.PREFERRED)
    request.session[LOGIN_KEY] = bytes_to_base64url(opts.challenge)
    return options_to_json(opts)


def authenticate(request, credential: dict):
    """The active user a passkey belongs to, after verifying its signature over this session's challenge."""
    challenge = request.session.pop(LOGIN_KEY, None)
    if not challenge:
        raise PasskeyError("That took too long. Try again.")
    key = Passkey.objects.select_related("user").filter(credential_id=str(credential.get("id", ""))).first()
    if key is None or not key.user.is_active:
        raise PasskeyError("This passkey isn't registered here. Sign in with your password, then add it.")
    try:
        v = verify_authentication_response(
            credential=credential, expected_challenge=base64url_to_bytes(challenge), expected_rp_id=rp_id(request),
            expected_origin=origin(request), credential_public_key=bytes(key.public_key),
            credential_current_sign_count=key.sign_count)
    except Exception as exc:
        raise PasskeyError("The passkey couldn't be verified. Try again.") from exc
    key.sign_count, key.last_used_at = v.new_sign_count, timezone.now()
    key.save(update_fields=["sign_count", "last_used_at"])
    return key.user


def parse(body: bytes) -> dict:
    try:
        data = json.loads(body or b"{}")
    except ValueError as exc:
        raise PasskeyError("Bad request.") from exc
    if not isinstance(data, dict) or not isinstance(data.get("credential"), dict):
        raise PasskeyError("Bad request.")
    return data
