from __future__ import annotations

from mock_upstream import create_mock_upstream


class MockASGIApp:
    def __init__(self) -> None:
        self._app = create_mock_upstream()

    async def __call__(self, scope, receive, send):
        await self._app(scope, receive, send)
