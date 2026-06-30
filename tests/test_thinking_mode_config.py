import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from dehydrator import Dehydrator


class RecordingChatClient:
    def __init__(self, content):
        self.calls = []
        self.content = content
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self._create)
        )

    async def _create(self, **kwargs):
        self.calls.append(kwargs)
        message = SimpleNamespace(content=self.content)
        choice = SimpleNamespace(message=message)
        return SimpleNamespace(choices=[choice])


@pytest.mark.asyncio
async def test_analyzer_sends_disabled_thinking_mode_when_configured(test_config):
    cfg = deepcopy(test_config)
    cfg["tagging"].update(
        api_key="test-key",
        model="deepseek-v4-flash",
        thinking_mode="disabled",
    )
    dehydrator = Dehydrator(cfg)
    client = RecordingChatClient(json.dumps({"domain": ["测试"], "valence": 0.5, "arousal": 0.3, "tags": [], "suggested_name": "测试"}))
    dehydrator.client = client

    result = await dehydrator._api_analyze("这是一段需要打标的长文本")

    assert result["domain"] == ["测试"]
    assert client.calls[0]["extra_body"] == {"thinking": {"type": "disabled"}}


@pytest.mark.asyncio
async def test_analyzer_omits_thinking_mode_by_default(test_config):
    cfg = deepcopy(test_config)
    cfg["tagging"].update(
        api_key="test-key",
        model="deepseek-v4-flash",
    )
    dehydrator = Dehydrator(cfg)
    client = RecordingChatClient(json.dumps({"domain": ["测试"], "valence": 0.5, "arousal": 0.3, "tags": [], "suggested_name": "测试"}))
    dehydrator.client = client

    await dehydrator._api_analyze("这是一段需要打标的长文本")

    assert "extra_body" not in client.calls[0]
