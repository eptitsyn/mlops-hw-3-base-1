"""Check the local agent and report provider availability separately."""

import os

import httpx
from rich import print


def main():
    status = httpx.get("http://127.0.0.1:8000/health").raise_for_status().json()
    print(status)
    if status["provider_configured"]:
        try:
            response = httpx.get(
                os.environ["OPENAI_BASE_URL"].rstrip("/") + "/models",
                headers={"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"},
            )
            print("LLM /models", response.status_code)
        except httpx.HTTPError:
            print("LLM unavailable")
    else:
        print("LLM not configured")
    return 0 if status["ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
