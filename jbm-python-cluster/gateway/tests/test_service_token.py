import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from jbm_cluster_py.platform.gateway import service


class ServiceTokenTest(unittest.IsolatedAsyncioTestCase):
    async def test_token_formats_and_concurrent_reuse(self):
        token = {"access_token": "test-token", "expires_in": 30}
        for payload in (token, {"result": token}, {"data": token}):
            calls = []

            def exchange(request):
                calls.append(request.url.path)
                return httpx.Response(200, json=payload)

            async with httpx.AsyncClient(transport=httpx.MockTransport(exchange)) as client:
                provider = self.provider(client)
                tokens = await asyncio.gather(*(provider.get_token() for _ in range(5)))
            self.assertEqual(tokens, ["test-token"] * 5)
            self.assertEqual(calls, ["/oauth2/token"])

    async def test_failed_refresh_backs_off_and_never_returns_expired_token(self):
        clock = SimpleNamespace(now=0)
        calls = []

        def exchange(request):
            calls.append(request.url.path)
            if len(calls) == 1:
                return httpx.Response(200, json={"access_token": "first", "expires_in": 20})
            if len(calls) == 2:
                return httpx.Response(503)
            return httpx.Response(200, json={"access_token": "renewed", "expires_in": 20})

        async with httpx.AsyncClient(transport=httpx.MockTransport(exchange)) as client:
            with patch.object(service, "time", SimpleNamespace(monotonic=lambda: clock.now)):
                provider = self.provider(client)
                self.assertEqual(await provider.get_token(), "first")
                clock.now = 16
                self.assertEqual(await provider.get_token(), "first")
                clock.now = 20
                self.assertIsNone(await provider.get_token())
                self.assertEqual(len(calls), 2)
                clock.now = 21
                self.assertEqual(await provider.get_token(), "renewed")
                self.assertEqual(len(calls), 3)

    async def test_gateway_does_not_add_service_credentials_to_anonymous_requests(self):
        proxy = object.__new__(service.GatewayProxy)
        proxy.config = SimpleNamespace(service_name="gateway", port=6060)
        calls = []

        async def obtain_token():
            calls.append(True)
            return "service-token"

        proxy.service_tokens = SimpleNamespace(get_token=obtain_token)
        anonymous = {"x-internal-authorization": "external", "x-internal-service": "external"}
        await proxy._set_gateway_headers(anonymous, dict(anonymous))
        self.assertFalse(any(key.lower() == "x-internal-authorization" for key in anonymous))
        self.assertEqual(anonymous["X-Internal-Service"], "gateway")
        self.assertEqual(calls, [])
        authenticated = {"authorization": "Bearer user-token"}
        await proxy._set_gateway_headers(authenticated, dict(authenticated))
        self.assertEqual(authenticated["authorization"], "Bearer user-token")
        self.assertEqual(authenticated["X-Internal-Authorization"], "Bearer service-token")
        self.assertEqual(calls, [True])

    @staticmethod
    def provider(client):
        async def auth_instance(_name):
            return {"ip": "auth.test", "port": 7776}

        return service.ServiceTokenProvider(
            {"client-id": "test", "client-secret": "fixture"},
            SimpleNamespace(choose_instance=auth_instance),
            "gateway",
            client,
        )


if __name__ == "__main__":
    unittest.main()
