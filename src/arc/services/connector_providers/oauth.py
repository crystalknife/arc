"""How each provider's OAuth sign-in works. The flow that uses this is the same for all."""

from dataclasses import dataclass, field
from typing import Dict, Mapping, Tuple

from arc.domain.models import ConnectorProvider


@dataclass(frozen=True)
class OAuthProvider:
    """One provider's OAuth app. ARC's own client id and secret come from the environment."""

    authorize_url: str
    token_url: str
    #: The narrowest scopes that work. Empty means the provider cannot act.
    read_scopes: Tuple[str, ...]
    act_scopes: Tuple[str, ...] = ()
    client_id_setting: str = ""
    client_secret_setting: str = ""
    #: Added to the authorization address, for example to receive a refresh token.
    authorize_params: Mapping[str, str] = field(default_factory=dict)


def _google(scope: str) -> OAuthProvider:
    """Both Google connectors use one app, apart from the one for sign-in (see .env.example)."""
    return OAuthProvider(
        authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
        token_url="https://oauth2.googleapis.com/token",
        read_scopes=(f"https://www.googleapis.com/auth/{scope}",),
        client_id_setting="GOOGLE_CONNECTOR_CLIENT_ID",
        client_secret_setting="GOOGLE_CONNECTOR_CLIENT_SECRET",
        # Without "consent" Google sends a refresh token only the first time a person agrees.
        authorize_params={"access_type": "offline", "prompt": "consent"},
    )


OAUTH_PROVIDERS: Dict[ConnectorProvider, OAuthProvider] = {
    ConnectorProvider.GOOGLE_DRIVE: _google("drive.readonly"),
    ConnectorProvider.GMAIL: _google("gmail.readonly"),
}
