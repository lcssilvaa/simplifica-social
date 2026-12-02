"""Provedor Groq usado pelo chat e pelo questionário, sem chamadas ao importar."""

import asyncio
import json
import logging
from copy import deepcopy

from groq import APIConnectionError, APIError, APIStatusError, APITimeoutError, AsyncGroq

from app.core.exceptions import DomainError, LLMUnavailable
from app.services.official_ai_provider import OfficialAIProvider


logger = logging.getLogger(__name__)


def _error_details(error: APIStatusError) -> dict:
    body = error.body if isinstance(error.body, dict) else {}
    details = body.get("error", body)
    return details if isinstance(details, dict) else {}


def _can_retry_as_json(error: APIStatusError) -> bool:
    if error.status_code not in {400, 422}:
        return False
    details = _error_details(error)
    code = details.get("code")
    if code in ("json_validate_failed", "unsupported_response_format", "response_format_not_supported"):
        return True
    message = details.get("message", "")
    if not isinstance(message, str):
        return False
    message = message.lower()
    mentions_format = any(term in message for term in ("response_format", "json_schema", "structured output"))
    unsupported = any(term in message for term in ("not supported", "does not support", "unsupported", "not available"))
    return mentions_format and unsupported


def _log_rejection(error: APIStatusError) -> None:
    details = _error_details(error)
    code = details.get("code")
    # Somente metadados conhecidos: o corpo do erro pode conter o texto do cidadão.
    known_codes = (
        "json_validate_failed", "unsupported_response_format", "response_format_not_supported",
        "model_not_found", "model_decommissioned", "invalid_request_error",
        "invalid_api_key", "rate_limit_exceeded", "context_length_exceeded",
    )
    param = details.get("param")
    param = param.split(".", 1)[0] if isinstance(param, str) else None
    logger.warning(
        "Groq recusou a solicitação: HTTP %s; code=%s; param=%s.",
        error.status_code,
        code if code in known_codes else "desconhecido",
        param if param in ("model", "response_format", "messages", "max_completion_tokens", "temperature", "reasoning_effort") else "desconhecido",
    )


class GroqLLMProvider(OfficialAIProvider):
    """Extrai o perfil com Groq e preserva a apresentação das regras do projeto."""

    def __init__(self, api_key: str, model: str, timeout: float) -> None:
        self._api_key = api_key
        self.timeout = timeout
        super().__init__(completion=self._complete, model=model)

    async def _complete(
        self,
        *,
        model: str,
        instructions: str,
        input: dict[str, object],
        schema: dict[str, object],
    ) -> dict[str, object]:
        # O modo estrito exige todas as chaves. null representa ausência de atualização;
        # ChatService já preserva o perfil anterior quando recebe campos nulos.
        strict_schema = deepcopy(schema)
        strict_schema["required"] = list(strict_schema["properties"])
        for field in strict_schema["properties"].values():
            field.pop("default", None)
        messages = [
            {
                "role": "system",
                "content": instructions + "\nRetorne todas as chaves do schema. Use null nos campos não informados ou não corrigidos na mensagem atual.",
            },
            {"role": "user", "content": json.dumps(input, ensure_ascii=False)},
        ]
        options = {
            "model": model,
            "messages": messages,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "citizen_profile_updates",
                    "strict": True,
                    "schema": strict_schema,
                },
            },
            "temperature": 0,
            "max_completion_tokens": 2048,
            "stream": False,
        }
        try:
            async with asyncio.timeout(self.timeout):
                async with AsyncGroq(
                    api_key=self._api_key, timeout=self.timeout, max_retries=0
                ) as client:
                    try:
                        response = await client.chat.completions.create(**options)
                    except APIStatusError as error:
                        if not _can_retry_as_json(error):
                            raise
                        _log_rejection(error)
                        logger.warning("Repetindo a extração uma vez em modo JSON, com validação local do perfil.")
                        options["response_format"] = {"type": "json_object"}
                        options["messages"] = [
                            {
                                "role": "system",
                                "content": messages[0]["content"] + "\nResponda somente com um objeto JSON conforme este schema: " + json.dumps(strict_schema, ensure_ascii=False),
                            },
                            messages[1],
                        ]
                        # O timeout externo cobre as duas tentativas. Dados inválidos
                        # continuam sendo rejeitados antes de alterar a sessão.
                        response = await client.chat.completions.create(**options)
        except (APITimeoutError, TimeoutError):
            raise LLMUnavailable(
                "O Groq demorou para responder. Tente novamente ou ajuste GROQ_TIMEOUT_SECONDS."
            ) from None
        except APIConnectionError:
            raise LLMUnavailable(
                "Não foi possível conectar ao Groq. Confira a conexão e tente novamente."
            ) from None
        except APIStatusError as error:
            _log_rejection(error)
            if error.status_code in {401, 403}:
                detail = "Não foi possível autenticar ou acessar o modelo no Groq. Confira GROQ_API_KEY e as permissões do projeto."
            elif error.status_code == 429:
                detail = "O Groq atingiu o limite de solicitações. Aguarde um pouco e tente novamente."
            elif error.status_code == 404:
                detail = "O modelo configurado no Groq não foi encontrado ou não está disponível para sua conta. Confira GROQ_MODEL."
            elif error.status_code == 422:
                detail = "O Groq não conseguiu processar os dados da análise (HTTP 422). Tente novamente."
            elif error.status_code == 400:
                detail = "O Groq recusou a solicitação de análise (HTTP 400). Confira a configuração do modelo."
            else:
                detail = "O Groq está indisponível no momento. Tente novamente."
            raise LLMUnavailable(detail) from None
        except APIError:
            raise LLMUnavailable("Não foi possível processar a resposta do Groq. Tente novamente.") from None

        if not response.choices or response.choices[0].finish_reason != "stop":
            raise LLMUnavailable("O Groq não concluiu a análise. Tente novamente.")
        content = response.choices[0].message.content
        if not content:
            raise LLMUnavailable("O Groq não retornou os dados da análise. Tente novamente.")
        try:
            result = json.loads(content)
        except json.JSONDecodeError:
            raise DomainError("O Groq retornou dados inválidos. Tente novamente.") from None
        if not isinstance(result, dict):
            raise DomainError("O Groq retornou dados inválidos. Tente novamente.")
        return result
