from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str
    secret_key: str = "change-me-in-production"
    access_token_expire_days: int = 7
    admin_emails: str = ""
    # Vercel Cron envía "Authorization: Bearer $CRON_SECRET" a /jobs/diario
    cron_secret: str = ""
    # Service tokens para invocar procesos por API desde otros sistemas (p. ej. POST /whatsapp/lotes/procesar).
    # Separados por coma: permite rotar (agregar el nuevo, actualizar el cliente, quitar el viejo) sin cortar el servicio.
    service_tokens: str = ""
    # Perfiles de preferencias con IA (/jobs/perfiles). Sin API key el proceso queda desactivado.
    anthropic_api_key: str = ""
    perfiles_activo: bool = True
    perfiles_modelo: str = "claude-opus-5-5"
    perfiles_meses_historia: int = 12
    perfiles_max_por_lote: int = 500
    perfiles_max_productos: int = 100
    # WhatsApp Cloud API: clave Fernet para cifrar los secretos guardados en la base.
    # Si está vacía se deriva de SECRET_KEY (rotar SECRET_KEY dejaría ilegibles los secretos).
    whatsapp_encryption_key: str = ""
    base_url: str = "http://localhost:8000"
    frontend_urls: str = ""
    google_client_id: str = ""
    google_client_secret: str = ""
    facebook_app_id: str = ""
    facebook_app_secret: str = ""
    apple_client_id: str = ""
    apple_team_id: str = ""
    apple_key_id: str = ""
    apple_private_key: str = ""

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}

    @property
    def admin_emails_set(self) -> set[str]:
        return {e.strip().lower() for e in self.admin_emails.split(",") if e.strip()}

    @property
    def service_tokens_list(self) -> list[str]:
        return [t.strip() for t in self.service_tokens.split(",") if t.strip()]

    @property
    def frontend_urls_set(self) -> set[str]:
        return {u.strip().rstrip("/") for u in self.frontend_urls.split(",") if u.strip()}


settings = Settings()
