
import asyncio
import json
import httpx

from brain_client import BrainClient


def mock_backend(request):
    body = json.loads(request.content)

    if request.url.path == "/api/auth/login":
        assert body["email"] == "test@example.com"
        assert body["password"] == "mock-password"

        return httpx.Response(
            200,
            json={"id_token": "mock-cognito-token"}
        )

    if request.url.path == "/api/agent/chat":
        assert request.headers["Authorization"] == (
            "Bearer mock-cognito-token"
        )

        assert body["message"] == "List my MRI jobs"
        assert body["sessionId"]
        assert body["context"]["appId"] == "mroptimum"

        return httpx.Response(
            200,
            json={
                "message": "You have 2 completed MRI jobs.",
                "status": "complete",
                "traceId": "mock-trace-001",
                "citations": [],
                "actions": [],
                "data": {},
                "toolCalls": []
            }
        )

    return httpx.Response(404)


async def main():
    transport = httpx.MockTransport(mock_backend)

    client = BrainClient(
        base_url="https://mock-cloudmr.invalid",
        transport=transport,
        agent_calls_enabled=True,   # explicit opt-in; production never sets it
    )

    token = await client.login(
        email="test@example.com",
        password="mock-password"
    )

    assert token == "mock-cognito-token"
    print("PASS: Authentication")

    session_id = client.new_session()
    print("PASS: Session generation")

    response = await client.chat(
        message="List my MRI jobs",
        token=token,
        session_id=session_id
    )

    assert response["status"] == "complete"
    print("PASS: Chat request")
    print("PASS: Response parsing")

    print("\nBrain response:")
    print(json.dumps(response, indent=2))


def test_brain_client_mock():
    asyncio.run(main())


if __name__ == "__main__":
    asyncio.run(main())
