from functools import lru_cache

import boto3
from pydantic import model_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    keycloak_url: str
    keycloak_realm: str
    keycloak_connector_client_id: str
    keycloak_exchange_client_id: str
    keycloak_exchange_client_secret: str | None = None
    keycloak_exchange_client_secret_name: str | None = None
    restrackit_backend_client_id: str
    restrackit_base_url: str
    nutrition_table_name: str | None = None
    # Nome del secret con la mappa {"<sub>": {"email", "password"}}; se manca il modulo è spento.
    cookidoo_secret_name: str | None = None
    cookidoo_country: str = "it"
    cookidoo_language: str = "it-IT"
    cookidoo_device: str = "TM6"  # modello impostato sulle ricette create (TM5, TM6, TM7)
    mcp_public_base_url: str
    """Public URL this server is reached at (e.g. https://pantry-mcp.example.com).

    No trailing slash, no path — used to build the RFC 9728 protected-resource
    metadata document (``<mcp_public_base_url>/mcp`` as the resource, and the
    ``WWW-Authenticate`` header on 401 responses).
    """

    @model_validator(mode="after")
    def _resolve_exchange_client_secret(self) -> "Settings":
        """Fetch the exchange client secret from Secrets Manager if only its name is set.

        The installed aws-cdk-lib version has no direct Lambda-env-from-Secrets-Manager
        binding, so the Lambda gets the secret's NAME as a plain env var and this
        resolves the actual value once at process startup (get_settings is
        lru_cache'd, so this runs at most once per process).
        """
        if self.keycloak_exchange_client_secret is None:
            if not self.keycloak_exchange_client_secret_name:
                raise ValueError(
                    "Set KEYCLOAK_EXCHANGE_CLIENT_SECRET or "
                    "KEYCLOAK_EXCHANGE_CLIENT_SECRET_NAME"
                )
            client = boto3.client("secretsmanager")
            response = client.get_secret_value(SecretId=self.keycloak_exchange_client_secret_name)
            self.keycloak_exchange_client_secret = response["SecretString"]
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
