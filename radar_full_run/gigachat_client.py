from __future__ import annotations

import os
import time
import uuid
from pathlib import Path
from typing import Any

import requests
from dotenv import dotenv_values
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


OAUTH_URL = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
DEFAULT_API_BASE = "https://api.giga.chat/v1"
ROOT = Path(__file__).resolve().parent


def make_client() -> GigaChatClient:
    collector = ROOT / "competitor_collector"
    settings = {}
    ca_bundle = None
    for env_file in (ROOT / ".env", collector / ".env"):
        values = dotenv_values(env_file, encoding="utf-8-sig")
        settings.update({name: value for name, value in values.items() if value})
        if values.get("GIGACHAT_CA_BUNDLE"):
            ca_bundle = env_file.parent / Path(values["GIGACHAT_CA_BUNDLE"]).expanduser()

    settings.update(os.environ)
    if os.getenv("GIGACHAT_CA_BUNDLE"):
        ca_bundle = Path(_resolve_ca_bundle(os.environ["GIGACHAT_CA_BUNDLE"]))
    default_ca = collector / "certs" / "russian_trusted_root_ca.pem"
    if ca_bundle is None and default_ca.is_file():
        ca_bundle = default_ca
    if ca_bundle is not None and not ca_bundle.is_file():
        raise ValueError(f"Файл GIGACHAT_CA_BUNDLE не найден: {ca_bundle}")

    client = GigaChatClient(
        authorization_key=settings.get("GIGACHAT_AUTHORIZATION_KEY"),
        scope=settings.get("GIGACHAT_SCOPE"),
        model=settings.get("GIGACHAT_MODEL"),
        api_base=settings.get("GIGACHAT_API_BASE"),
        ca_bundle=str(ca_bundle.resolve()) if ca_bundle else None,
        verify_ssl=True,
        timeout=30,
    )
    if not client.is_configured:
        raise ValueError("Укажите GIGACHAT_AUTHORIZATION_KEY в .env или в переменной окружения.")
    return client


def _resolve_ca_bundle(value: str) -> str:
    path = Path(value.strip()).expanduser()
    if path.is_absolute():
        return str(path)

    for base in (Path.cwd(), ROOT):
        candidate = base / path
        if candidate.is_file():
            return str(candidate.resolve())
    return str((ROOT / path).resolve())


class GigaChatError(RuntimeError):
    """Safe, user-facing GigaChat API error."""


class GigaChatClient:
    """Small REST client for GigaChat with in-memory OAuth token caching."""

    def __init__(
        self,
        authorization_key: str | None = None,
        scope: str | None = None,
        model: str | None = None,
        api_base: str | None = None,
        verify_ssl: bool | None = None,
        ca_bundle: str | None = None,
        timeout: int = 60,
        session: requests.Session | None = None,
    ) -> None:
        self.authorization_key = (authorization_key or os.getenv("GIGACHAT_AUTHORIZATION_KEY", "")).strip()
        if self.authorization_key.lower().startswith("basic "):
            self.authorization_key = self.authorization_key[6:].strip()
        self.scope = (scope or os.getenv("GIGACHAT_SCOPE", "GIGACHAT_API_PERS")).strip()
        self.model = (model or os.getenv("GIGACHAT_MODEL", "GigaChat-2-Pro")).strip()
        self.api_base = (api_base or os.getenv("GIGACHAT_API_BASE", DEFAULT_API_BASE)).rstrip("/")
        self.timeout = timeout
        bundle_path = ca_bundle or os.getenv("GIGACHAT_CA_BUNDLE", "")
        self.ca_bundle = _resolve_ca_bundle(bundle_path) if bundle_path.strip() else None
        if verify_ssl is None:
            raw_verify = os.getenv("GIGACHAT_VERIFY_SSL", "true").strip().casefold()
            verify_ssl = raw_verify not in {"0", "false", "no", "off"}
        self.verify_ssl: bool | str = self.ca_bundle if self.ca_bundle else bool(verify_ssl)

        self.session = session or requests.Session()
        retry = Retry(
            total=2,
            connect=2,
            read=1,
            backoff_factor=0.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET"}),
            respect_retry_after_header=True,
        )
        self.session.mount("https://", HTTPAdapter(max_retries=retry))
        self._access_token: str | None = None
        self._token_expires_at = 0.0

    @property
    def is_configured(self) -> bool:
        return bool(self.authorization_key and "ВСТАВЬ_СЮДА" not in self.authorization_key)

    def _request_error(self, label: str, exc: requests.RequestException) -> GigaChatError:
        if isinstance(exc, requests.exceptions.SSLError):
            return GigaChatError(
                f"{label}: ошибка проверки SSL-сертификата. Проверьте подключение и сертификаты "
                "Минцифры. При необходимости укажите путь к официальному CA bundle в "
                "GIGACHAT_CA_BUNDLE. Не отключайте проверку SSL без крайней необходимости."
            )
        if isinstance(exc, requests.exceptions.Timeout):
            return GigaChatError(f"{label}: истекло время ожидания ответа. {exc}")
        if isinstance(exc, requests.exceptions.ConnectionError):
            return GigaChatError(f"{label}: не удалось установить сетевое соединение. {exc}")
        return GigaChatError(f"{label}: {exc}")

    @staticmethod
    def _response_detail(response: requests.Response) -> str:
        try:
            payload = response.json()
            if isinstance(payload, dict):
                error = payload.get("message") or payload.get("error_description") or payload.get("error")
                if isinstance(error, dict):
                    error = error.get("message") or str(error)
                if error:
                    return str(error)[:700]
        except ValueError:
            pass
        return (response.text or "").strip()[:700]

    def get_access_token(self, force_refresh: bool = False) -> str:
        if not self.is_configured:
            raise GigaChatError(
                "Не задан GIGACHAT_AUTHORIZATION_KEY. Укажите ключ в .env или в переменной окружения."
            )

        now = time.time()
        if not force_refresh and self._access_token and now < self._token_expires_at - 60:
            return self._access_token

        headers = {
            "Authorization": f"Basic {self.authorization_key}",
            "RqUID": str(uuid.uuid4()),
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        }
        try:
            response = self.session.post(
                OAUTH_URL,
                headers=headers,
                data={"scope": self.scope},
                timeout=self.timeout,
                verify=self.verify_ssl,
            )
            if not response.ok:
                detail = self._response_detail(response)
                raise GigaChatError(
                    f"GigaChat OAuth вернул HTTP {response.status_code}. {detail or 'Проверьте Authorization key и GIGACHAT_SCOPE.'}"
                )
            payload = response.json()
        except GigaChatError:
            raise
        except requests.RequestException as exc:
            raise self._request_error("Не удалось получить OAuth-токен GigaChat", exc) from exc
        except ValueError as exc:
            raise GigaChatError("GigaChat OAuth вернул некорректный JSON.") from exc

        token = payload.get("access_token")
        if not token:
            raise GigaChatError("В ответе GigaChat OAuth отсутствует access_token.")

        expires_at = payload.get("expires_at")
        try:
            expires = float(expires_at) if expires_at is not None else now + 1800
            # Defensive support for millisecond Unix timestamps.
            if expires > 10**12:
                expires /= 1000
        except (TypeError, ValueError):
            expires = now + 1800

        self._access_token = str(token)
        self._token_expires_at = max(now + 60, expires)
        return self._access_token

    def _authorized_request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        token = self.get_access_token()
        headers = dict(kwargs.pop("headers", {}) or {})
        headers["Authorization"] = f"Bearer {token}"
        headers.setdefault("Accept", "application/json")
        try:
            response = self.session.request(
                method,
                f"{self.api_base}{path}",
                headers=headers,
                timeout=kwargs.pop("timeout", self.timeout),
                verify=self.verify_ssl,
                **kwargs,
            )
            if response.status_code == 401:
                # Access tokens live for 30 minutes. Refresh once on an expired token.
                token = self.get_access_token(force_refresh=True)
                headers["Authorization"] = f"Bearer {token}"
                response = self.session.request(
                    method,
                    f"{self.api_base}{path}",
                    headers=headers,
                    timeout=self.timeout,
                    verify=self.verify_ssl,
                    **kwargs,
                )
            if not response.ok:
                detail = self._response_detail(response)
                raise GigaChatError(
                    f"GigaChat API вернул HTTP {response.status_code}. {detail or 'Проверьте модель, scope и доступ проекта.'}"
                )
            return response
        except GigaChatError:
            raise
        except requests.RequestException as exc:
            raise self._request_error("Ошибка запроса к GigaChat API", exc) from exc

    def list_models(self) -> list[dict[str, Any]]:
        response = self._authorized_request("GET", "/models")
        try:
            payload = response.json()
        except ValueError as exc:
            raise GigaChatError("GigaChat вернул некорректный список моделей.") from exc
        models = payload.get("data", []) if isinstance(payload, dict) else []
        return [item for item in models if isinstance(item, dict)]

    def chat_json(
        self,
        messages: list[dict[str, str]],
        schema: dict[str, Any],
        model: str | None = None,
        temperature: float = 0.0,
    ) -> dict[str, Any]:
        body = {
            "model": model or self.model,
            "messages": messages,
            "temperature": temperature,
            "response_format": {
                "type": "json_schema",
                "schema": schema,
                "strict": True,
            },
        }
        response = self._authorized_request(
            "POST",
            "/chat/completions",
            headers={"Content-Type": "application/json"},
            json=body,
        )
        try:
            payload = response.json()
            content = payload["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise GigaChatError("Не удалось прочитать ответ GigaChat Chat Completions.") from exc

        if isinstance(content, list):
            content = "".join(
                str(part.get("text", "")) for part in content if isinstance(part, dict)
            )
        if not isinstance(content, str):
            raise GigaChatError("GigaChat вернул ответ не в текстовом JSON-формате.")

        import json
        import re

        cleaned = content.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE).strip()
        try:
            result = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise GigaChatError("GigaChat вернул невалидный JSON, хотя был запрошен структурированный ответ.") from exc
        if not isinstance(result, dict):
            raise GigaChatError("Ожидался JSON-объект от GigaChat.")
        return result

    def test_connection(self) -> dict[str, Any]:
        models = self.list_models()
        model_ids = [str(item.get("id")) for item in models if item.get("id")]
        return {
            "ok": True,
            "configured_model": self.model,
            "model_available": self.model in model_ids,
            "models": model_ids,
            "scope": self.scope,
        }
