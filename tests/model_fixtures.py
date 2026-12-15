import json

from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel


def tool_model(*calls, answer=None):
    async def stream(messages, info):
        context = json.loads(messages[0].parts[-1].content)
        results = [
            part.content
            for message in messages
            for part in message.parts
            if isinstance(part, ToolReturnPart)
        ]
        if len(results) < len(calls):
            name, args = calls[len(results)]
            yield {
                0: DeltaToolCall(
                    name, json.dumps(args(context) if callable(args) else args)
                )
            }
        else:
            yield answer(context, results) if answer else "Готово."

    return FunctionModel(stream_function=stream)


def account_model(*additional_calls):
    def answer(context, results):
        return f"Тариф {results[0]['plan']}. "

    return tool_model(("get_account", {}), *additional_calls, answer=answer)


def draft_model():
    def arguments(context):
        return {
            "draft": {
                "subject": "Проверка обращения",
                "description": context["question"],
                "service_id": "search",
            }
        }

    return tool_model(("create_ticket", arguments))


def memory_model():
    def answer(context, results):
        return (
            " ".join(fact["text"] for fact in context["memory"])
            or "Нет сохранённых сведений."
        )

    return tool_model(answer=answer)
