import asyncio
import json

from app.config import Settings
from app.llm import RequirementExtractor


def test_responses_relay_supports_empty_key_and_sends_evidence(monkeypatch):
    captured = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "output": [
                    {"type": "reasoning", "content": []},
                    {
                        "type": "message",
                        "content": [{"text": '```json\n{"is_requirement":false,"requirements":[]}\n```'}],
                    },
                ]
            }

    class Client:
        def __init__(self, **kwargs):
            captured["client_kwargs"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, json, headers):
            captured.update(url=url, payload=json, headers=headers)
            return Response()

    monkeypatch.setattr("app.llm.httpx.AsyncClient", Client)
    settings = Settings(
        _env_file=None,
        llm_base_url="https://relay.example/codex",
        llm_api_key="",
        llm_model="",
    )
    messages = [{
        "source_message_id": "m1",
        "sender_role": "customer",
        "content": "截图中导出报错",
        "attachments": [{"file_name": "error.png", "ocr_text": "权限不足"}],
    }]

    result = asyncio.run(RequirementExtractor(settings)._remote(messages, "", "m1"))

    assert result.backend == "remote-responses"
    assert captured["url"] == "https://relay.example/codex/responses"
    assert "Authorization" not in captured["headers"]
    assert "model" not in captured["payload"]
    prompt = json.loads(captured["payload"]["input"])
    assert prompt["messages"][0]["attachments"][0]["ocr_text"] == "权限不足"
    assert prompt["rules"]["source_message_ids_must_include_trigger_message"] is True
