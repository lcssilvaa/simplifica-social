import json
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient
from groq import APIConnectionError, APIStatusError, APITimeoutError
from groq.resources.chat.completions import AsyncCompletions
from groq.types.chat import ChatCompletion
from pydantic import ValidationError

from app.core.config import Settings, get_settings
from app.main import create_app
from app.models.citizen import CitizenProfile
from app.services.groq import GroqLLMProvider


def settings(**updates):
    return Settings(llm_provider="groq", groq_api_key="unit-test-secret", **updates)


def completion(content, finish_reason="stop"):
    return ChatCompletion(
        id="groq-test", created=0, model="openai/gpt-oss-120b",
        object="chat.completion",
        choices=[{
            "index": 0, "finish_reason": finish_reason,
            "message": {"role": "assistant", "content": content},
        }],
    )


def mock_completion(monkeypatch, content=None, error=None):
    create = AsyncMock(return_value=completion(content), side_effect=error)
    monkeypatch.setattr(AsyncCompletions, "create", create)
    return create


def send(client, session_id, message):
    return client.post("/api/chat", json={"session_id": session_id, "message": message})


def test_groq_is_selected_and_keeps_context_and_rules(monkeypatch):
    create = mock_completion(monkeypatch, '{"idade":67,"quantidade_pessoas_familia":1}')
    with TestClient(create_app(settings())) as client:
        assert isinstance(client.app.state.chat_service.llm.provider, GroqLLMProvider)
        session_id = client.post("/api/sessions", json={}).json()["session_id"]
        first = send(client, session_id, "Completei sessenta e sete anos e vivo só")
        assert first.status_code == 200
        assert first.json()["profile"]["idade"] == 67
        assert "análise preliminar" not in first.json()["message"]
        assert "não confirma direito" not in first.json()["message"]
        assert first.json()["message"].endswith(first.json()["questions"][0])

        create.return_value = completion('{"renda_familiar":600}')
        second = send(client, session_id, "600")
        assert second.json()["profile"]["idade"] == 67
        assert second.json()["profile"]["renda_per_capita"] == 600
        context = json.loads(create.call_args.kwargs["messages"][1]["content"])
        assert context["campo_pendente"] == "renda_familiar"
        assert context["perfil_anterior"]["idade"] == 67

        create.return_value = completion('{"idade":60}')
        corrected = send(client, session_id, "Corrigindo, tenho sessenta anos")
        assert corrected.json()["analyses"][0]["status"] == "INCOMPATIVEL"
        # Só a extração usa a API; a orientação segue os resultados das regras.
        assert create.await_count == 3
        request = create.call_args.kwargs
        assert request["stream"] is False
        assert request["temperature"] == 0
        schema = request["response_format"]["json_schema"]
        assert schema["strict"] is True
        assert set(schema["schema"]["required"]) == set(CitizenProfile.model_fields)
        assert schema["schema"]["additionalProperties"] is False
        assert "renda_per_capita" not in schema["schema"]["properties"]


def test_questionnaire_summary_uses_groq_and_returns_existing_contract(monkeypatch):
    mock_completion(monkeypatch, json.dumps({
        "idade": 32, "quantidade_pessoas_familia": 3, "renda_familiar": 600,
        "cadunico": True, "possui_deficiencia": False,
    }))
    with TestClient(create_app(settings())) as client:
        session_id = client.post("/api/sessions", json={}).json()["session_id"]
        response = send(client, session_id,
            "Tenho 32 anos. Somos 3 pessoas. Renda familiar de R$ 600,00. "
            "Tenho Cadastro Único. Não tenho deficiência.")
        assert response.status_code == 200
        data = response.json()
        assert data["profile"]["renda_per_capita"] == 200
        bolsa = next(item for item in data["analyses"] if item["codigo"] == "BOLSA_FAMILIA")
        assert bolsa["status"] == "COMPATIVEL"
        assert {"session_id", "message", "profile", "analyses", "questions"} <= data.keys()


def test_null_updates_preserve_profile_and_zero_and_false_are_kept(monkeypatch):
    create = mock_completion(monkeypatch, '{"idade":30,"renda_familiar":0,"cadunico":false}')
    with TestClient(create_app(settings())) as client:
        session_id = client.post("/api/sessions", json={}).json()["session_id"]
        first = send(client, session_id, "Tenho 30 anos, sem renda e sem Cadastro Único").json()
        assert first["profile"]["renda_familiar"] == 0
        assert first["profile"]["cadunico"] is False
        create.return_value = completion(json.dumps(dict.fromkeys(CitizenProfile.model_fields)))
        unknown = send(client, session_id, "Não sei informar").json()
        assert unknown["profile"] == first["profile"]
        assert unknown["questions"] == first["questions"]


@pytest.mark.parametrize("content, status", [
    ("não é JSON", 400), ("", 503), ("[]", 400),
    ('{"idade":-1}', 400), ('{"idade":"67"}', 400),
    ('{"renda_per_capita":100}', 400), ('{"direito_garantido":true}', 400),
])
def test_invalid_groq_output_does_not_change_session(monkeypatch, content, status):
    mock_completion(monkeypatch, content)
    with TestClient(create_app(settings())) as client:
        session = client.post("/api/sessions", json={}).json()
        response = send(client, session["session_id"], "Tenho 67 anos")
        assert response.status_code == status
        assert client.get(f'/api/sessions/{session["session_id"]}').json() == session


@pytest.mark.parametrize("finish_reason", ["length", "tool_calls"])
def test_incomplete_response_is_not_applied(monkeypatch, finish_reason):
    create = mock_completion(monkeypatch)
    create.return_value = completion('{"idade":67}', finish_reason)
    with TestClient(create_app(settings())) as client:
        session = client.post("/api/sessions", json={}).json()
        assert send(client, session["session_id"], "Tenho 67 anos").status_code == 503
        assert client.get(f'/api/sessions/{session["session_id"]}').json() == session


@pytest.mark.parametrize("kind", ["timeout", "connection", 400, 401, 403, 404, 429, 500])
def test_groq_failure_is_safe_and_preserves_session(monkeypatch, kind):
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    if kind == "timeout":
        error = APITimeoutError(request=request)
    elif kind == "connection":
        error = APIConnectionError(request=request, message="private data")
    else:
        error = APIStatusError("private data", response=httpx.Response(kind, request=request), body={"private": "unit-test-secret"})
    mock_completion(monkeypatch, error=error)
    with TestClient(create_app(settings())) as client:
        session = client.post("/api/sessions", json={}).json()
        response = send(client, session["session_id"], "Tenho 67 anos")
        assert response.status_code == 503
        assert "private data" not in response.text
        assert "unit-test-secret" not in response.text
        assert client.get(f'/api/sessions/{session["session_id"]}').json() == session


def test_groq_configuration_and_secret_protection(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "groq")
    monkeypatch.setenv("GROQ_API_KEY", "unit-test-secret")
    monkeypatch.setenv("GROQ_MODEL", "openai/gpt-oss-20b")
    monkeypatch.setenv("GROQ_TIMEOUT_SECONDS", "15")
    config = get_settings()
    assert config.llm_provider == "groq"
    assert config.groq_model == "openai/gpt-oss-20b"
    assert config.groq_timeout_seconds == 15
    assert config.groq_api_key.get_secret_value() == "unit-test-secret"
    assert "unit-test-secret" not in repr(config)
    with pytest.raises(ValidationError, match="Configure GROQ_API_KEY"):
        Settings(llm_provider="groq")
    with pytest.raises(ValidationError) as invalid:
        settings(groq_timeout_seconds=0)
    assert "unit-test-secret" not in str(invalid.value)


def rejection(status, **details):
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    return APIStatusError("private data", response=httpx.Response(status, request=request), body={"error": details})


@pytest.mark.parametrize("error", [
    rejection(400, code="json_validate_failed"),
    rejection(400, message="response_format json_schema is not supported with this model"),
    rejection(422, code="unsupported_response_format"),
])
def test_first_message_recovers_from_structured_output_rejection(monkeypatch, error):
    create = mock_completion(monkeypatch)
    create.side_effect = [error, completion(json.dumps(dict.fromkeys(CitizenProfile.model_fields)))]
    with TestClient(create_app(settings())) as client:
        session_id = client.post("/api/sessions", json={}).json()["session_id"]
        response = send(client, session_id, "Oi")
        assert response.status_code == 200
        assert response.json()["questions"]
        assert response.json()["profile"]["idade"] is None
        assert create.await_count == 2
        first, second = [call.kwargs for call in create.await_args_list]
        assert first["response_format"]["type"] == "json_schema"
        assert second["response_format"] == {"type": "json_object"}
        assert json.loads(second["messages"][1]["content"])["mensagem"] == "Oi"
        fallback_schema = json.loads(second["messages"][0]["content"].split("conforme este schema: ", 1)[1])
        assert set(fallback_schema["properties"]) == set(CitizenProfile.model_fields)
        assert "renda_per_capita" not in fallback_schema["properties"]


def test_invalid_fallback_output_does_not_change_session(monkeypatch):
    create = mock_completion(monkeypatch)
    create.side_effect = [rejection(400, code="json_validate_failed"), completion('{"idade":-1}')]
    with TestClient(create_app(settings())) as client:
        session = client.post("/api/sessions", json={}).json()
        assert send(client, session["session_id"], "Oi").status_code == 400
        assert client.get(f'/api/sessions/{session["session_id"]}').json() == session


def test_fallback_is_limited_and_logs_do_not_expose_data(monkeypatch, caplog):
    create = mock_completion(monkeypatch)
    error = rejection(400, code="json_validate_failed", message="private data unit-test-secret", failed_generation="private data")
    create.side_effect = [error, error]
    with TestClient(create_app(settings())) as client:
        session = client.post("/api/sessions", json={}).json()
        response = send(client, session["session_id"], "Oi")
        assert response.status_code == 503
        assert "HTTP 400" in response.json()["detail"]
        assert create.await_count == 2
        assert "json_validate_failed" in caplog.text
        assert "private data" not in caplog.text
        assert "unit-test-secret" not in caplog.text
        assert client.get(f'/api/sessions/{session["session_id"]}').json() == session


@pytest.mark.parametrize("error", [
    rejection(400, code="invalid_request_error", message="temperature is not supported"),
    rejection(404, code="model_not_found"),
    rejection(422, message="invalid data"),
])
def test_unrelated_rejections_are_not_retried(monkeypatch, error):
    create = mock_completion(monkeypatch, error=error)
    with TestClient(create_app(settings())) as client:
        session_id = client.post("/api/sessions", json={}).json()["session_id"]
        response = send(client, session_id, "Oi")
        assert response.status_code == 503
        assert create.await_count == 1
