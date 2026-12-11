import json

import httpx
from openai import AsyncOpenAI
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from test_boundary import client
from test_system import ask

from app import agent


async def test_openai_protocol(stack):
    db, transport = stack
    calls = []

    async def respond(request):
        body = json.loads(request.content)
        assert body["stream"] and body["tools"]
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(429, json={"error": {"message": "rate limit"}})
        if len(calls) == 2:
            delta = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "a",
                        "type": "function",
                        "function": {"name": "get_account", "arguments": "{}"},
                    }
                ],
            }
            reason = "tool_calls"
        else:
            assert "Team" in str(body["messages"])
            delta = {"role": "assistant", "content": "Team"}
            reason = "stop"
        chunk = {
            "id": "chatcmpl-demo",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "qwen/qwen3.8-omni-flash",
            "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 3, "total_tokens": 23},
        }
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text="data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n",
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        sdk = AsyncOpenAI(api_key="mock", http_client=http, max_retries=0)
        model = OpenAIChatModel(
            "qwen/qwen3.8-omni-flash", provider=OpenAIProvider(openai_client=sdk)
        )
        async with client(agent.create(db, transport, model)) as api:
            row = await ask(api, "Тариф?")
            assert row["answer"] == "Team", row["trace"]
            assert row["trace"]["input"] == 40 and row["trace"]["output"] == 6
            assert len(calls) == len(row["trace"]["calls"]) == 3
