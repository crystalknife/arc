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


OAUTH_PROVIDERS: Dict[ConnectorProvider, OAuthProvider] = {}
