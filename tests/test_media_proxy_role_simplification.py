"""媒体反代职责收敛回归测试。"""
from __future__ import annotations

import asyncio
import concurrent.futures
import importlib
import importlib.util
import json
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx
from starlette.requests import Request

from app.modules.media_proxy import _UpstreamClient
from tests.support import InitializedWebTestCase, IsolatedDatabaseTestCase


def _runtime_app(instance_id=9, pool=None):
    from app.modules import media_proxy

    app = media_proxy.create_proxy_app(
        {
            "id": instance_id,
            "enabled": 1,
            "upstream_url": "http://127.0.0.1:8096",
        }
    )
    if pool is not None:
        app.state.upstream_client = pool
    return app


class MediaServerProfileTests(unittest.TestCase):
    def test_profile_resolver_module_exists(self):
        assert (importlib.util.find_spec("app.modules.media_server_profiles")) is not None, "缺少服务端媒体服务器配置解析模块"

    def test_configured_jellyfin_is_resolved_server_side(self):
        spec = importlib.util.find_spec("app.modules.media_server_profiles")
        assert (spec) is not None, "缺少服务端媒体服务器配置解析模块"
        profiles = importlib.import_module("app.modules.media_server_profiles")
        row = {
            "id": 7,
            "config_source": "configured:jellyfin",
            "server_type": "jellyfin",
            "upstream_url": "",
            "api_key": "",
            "enabled": 1,
        }
        values = {
            "JELLYFIN_ENABLED": "true",
            "JELLYFIN_URL": "http://127.0.0.1:8096",
            "JELLYFIN_API_KEY": "server-secret",
        }
        with (
            patch.object(
                profiles.config,
                "get",
                side_effect=lambda key, default="": values.get(key, default),
            ),
            patch.object(profiles.config, "get_bool", return_value=True),
        ):
            resolved = profiles.resolve_proxy_instance(row)
        self.assertEqual(resolved["upstream_url"], "http://127.0.0.1:8096")
        self.assertEqual(resolved["api_key"], "server-secret")
        self.assertEqual(resolved["server_type"], "jellyfin")
class MediaProxyProfileApiTests(InitializedWebTestCase):
    @staticmethod
    def _csrf_token(response) -> str:
        import re
        match = re.search(r'name="csrf_token" (?:content|value)="([^"]+)"', response.text)
        if not match:
            raise AssertionError("页面未输出 CSRF Token")
        return match.group(1)

    def test_manual_binding_is_written_only_to_the_upstream_seen_by_the_editor(self):
        from fastapi.testclient import TestClient

        from app.main import create_app
        from app.repositories import media_proxy as repository
        from tests.test_config_empty_values_api import login

        form = {
            "name": "客厅",
            "server_type": "emby",
            "listen_host": "127.0.0.1",
            "listen_port": 31654,
            "upstream_url": "http://192.168.10.10:8096/emby",
            "enabled": "false",
        }
        binding = {
            "media_item_id": "42", "media_source_id": "12",
            "source_type": "guangya", "guangya_file_id": "542", "enabled": "false",
        }
        with TestClient(create_app(start_background=False)) as client:
            headers = login(client)
            root = "/api/media-proxy"
            response = client.post(root, json=form, headers=headers)
            self.assertEqual(response.status_code, 201, response.text)
            old = response.json()["instance"]
            instance_id = old["id"]
            old_identity = old["upstream_identity"]
            path = f"{root}/{instance_id}"
            bindings = f"{path}/bindings"

            original = client.post(bindings, headers=headers, json={
                **binding, "media_item_id": "41", "enabled": True, "upstream_identity": old_identity,
            })
            self.assertEqual(original.status_code, 201, original.text)
            updated = client.put(path, headers=headers, json={
                **form, "upstream_url": "http://192.168.10.20:8096/emby",
            })
            self.assertEqual(updated.status_code, 200, updated.text)
            stale = client.post(bindings, headers=headers, json={
                **binding, "upstream_identity": old_identity,
            })
            self.assertEqual(stale.status_code, 409, stale.text)
            rows = client.get(bindings).json()
            self.assertEqual([(row["media_item_id"], row["needs_review"]) for row in rows], [("41", True)])
            self.assertEqual(client.post(bindings, headers=headers, json=binding).status_code, 400)

            current = next(row for row in client.get(root).json() if row["id"] == instance_id)
            self.assertFalse(old["enabled"])
            self.assertFalse(current["enabled"])
            self.assertNotEqual(old["upstream_identity"], current["upstream_identity"])
            fresh = client.post(bindings, headers=headers, json={
                **binding, "upstream_identity": current["upstream_identity"],
            })
            self.assertEqual(fresh.status_code, 201, fresh.text)
            self.assertFalse(fresh.json()["binding"]["enabled"])
            self.assertIsNone(repository.get_media_proxy_binding(
                instance_id, ("42",), ("12",), upstream_identity=current["upstream_identity"],
            ))
            live = client.post(bindings, headers=headers, json={
                **binding, "media_item_id": "43", "enabled": True,
                "upstream_identity": current["upstream_identity"],
            })
            self.assertEqual(live.status_code, 201, live.text)
            matched = repository.get_media_proxy_binding(
                instance_id, ("43",), ("12",), upstream_identity=current["upstream_identity"],
            )
            self.assertIsNotNone(matched)
            self.assertEqual(matched["guangya_file_id"], "542")

    def test_configured_profile_switch_between_validation_and_binding_write(self):
        from fastapi.testclient import TestClient

        from app.main import create_app
        from app.repositories import media_proxy as repository
        from tests.test_config_empty_values_api import login

        source = "http://192.168.10.10:8096/jellyfin"
        destination = "http://192.168.10.20:8096/jellyfin"
        with (
            patch.dict("os.environ", JELLYFIN_URL=source, JELLYFIN_ENABLED="1", JELLYFIN_API_KEY="fixture-key") as environment,
            TestClient(create_app(start_background=False)) as client,
        ):
            headers = login(client)
            root = "/api/media-proxy"
            reply = client.post(root, headers=headers, json={
                "name": "配置档案", "config_source": "configured:jellyfin",
                "listen_host": "127.0.0.1", "listen_port": 31655, "enabled": False,
            })
            self.assertEqual(reply.status_code, 201, reply.text)
            instance = reply.json()["instance"]
            self.assertEqual(instance["upstream_url"], source)
            instance_id = instance["id"]
            path = f"{root}/{instance_id}/bindings"
            create = repository.create_media_proxy_binding

            def switch_profile_before_write(**kwargs):
                environment["JELLYFIN_URL"] = destination
                return create(**kwargs)

            binding = {
                "media_item_id": "42", "media_source_id": "12", "source_type": "guangya",
                "guangya_file_id": "542", "upstream_identity": instance["upstream_identity"],
            }
            with patch.object(repository, "create_media_proxy_binding", side_effect=switch_profile_before_write):
                stale = client.post(path, json=binding, headers=headers)
            self.assertEqual(stale.status_code, 409, stale.text)
            self.assertEqual(client.get(path).json(), [])
            fresh = next(row for row in client.get(root).json() if row["id"] == instance_id)
            self.assertEqual(fresh["upstream_url"], destination)
            self.assertNotEqual(fresh["upstream_identity"], instance["upstream_identity"])
            response = client.post(path, json={
                **binding, "upstream_identity": fresh["upstream_identity"],
            }, headers=headers)
            self.assertEqual(response.status_code, 201, response.text)

    def test_profiles_and_configured_instance_do_not_expose_secret(self):
        from fastapi.testclient import TestClient

        import app.modules.media_server_profiles as profiles
        from app.config import web_credentials
        from app.main import create_app

        values = {
            "MEDIAFLUX_INITIALIZED": "1",
            "WEB_SECRET_KEY": "media-proxy-profile-test-secret",
            "ENV_WEB_PASSPORT": "admin",
            "ENV_WEB_PASSWORD": "123456",
            "JELLYFIN_ENABLED": "true",
            "JELLYFIN_URL": "http://127.0.0.1:8096",
            "JELLYFIN_API_KEY": "server-secret",
            "EMBY_ENABLED": "false",
            "EMBY_URL": "",
            "EMBY_TOKEN": "",
        }
        with tempfile.TemporaryDirectory() as root, \
             patch("app.database.DB_PATH", Path(root) / "profile-api.db"), \
             patch.object(profiles.config, "get", side_effect=lambda key, default="": values.get(key, default)), \
             patch.object(profiles.config, "get_bool", side_effect=lambda key, default=False: values.get(key, str(default)).lower() in {"1", "true", "yes", "on"}):
            from app import database

            database.init_db()
            with TestClient(create_app(), raise_server_exceptions=False) as client:
                login_page = client.get("/login")
                username, password = web_credentials()
                login = client.post(
                    "/login",
                    data={
                        "csrf_token": self._csrf_token(login_page),
                        "username": username,
                        "password": password,
                    },
                    follow_redirects=False,
                )
                self.assertEqual(login.status_code, 302)
                settings = client.get("/settings")
                headers = {"X-CSRF-Token": self._csrf_token(settings)}

                response = client.get("/api/media-proxy/profiles")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertNotIn("credential", response.text)
                self.assertNotIn("server-secret", response.text)

                created = client.post(
                    "/api/media-proxy",
                    headers=headers,
                    json={
                        "name": "Configured Jellyfin",
                        "config_source": "configured:jellyfin",
                        "listen_host": "127.0.0.1",
                        "listen_port": 18098,
                        "enabled": False,
                    },
                )
                self.assertEqual(created.status_code, 201, created.text)
                instance = created.json()["instance"]
                self.assertEqual(instance["config_source"], "configured:jellyfin")
                self.assertEqual(instance["upstream_url"], "http://127.0.0.1:8096")
                self.assertNotIn("server-secret", created.text)


class MediaProxyInstanceApiTests(IsolatedDatabaseTestCase):
    def test_custom_api_key_mask_preserves_and_explicit_empty_clears(self):
        from app.repositories import media_proxy as repository
        from app.routes import media_proxy_api

        instance_id = repository.add_media_proxy_instance(
            name="Custom source",
            server_type="jellyfin",
            upstream_url="http://127.0.0.1:8096",
            api_key="original-secret",
            listen_host="127.0.0.1",
            listen_port=18103,
            enabled=0,
        )
        request = cast(Request, SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            background_services_enabled=False,
        ))))
        body = {
            "name": "Custom source",
            "config_source": "custom",
            "server_type": "jellyfin",
            "upstream_url": "http://127.0.0.1:8096",
            "listen_host": "127.0.0.1",
            "listen_port": 18103,
            "enabled": False,
        }
        with patch.object(media_proxy_api, "require_api_login", return_value=None):
            for submitted, expected in (
                ("********", "original-secret"),
                ("", ""),
                ("replacement-secret", "replacement-secret"),
            ):
                with self.subTest(submitted=submitted):
                    response = asyncio.run(media_proxy_api.update_instance(
                        instance_id, request, {**body, "api_key": submitted},
                    ))
                    self.assertEqual(response.status_code, 200)
                    saved = repository.get_media_proxy_instance(instance_id)
                    self.assertIsNotNone(saved)
                    self.assertEqual(saved["api_key"], expected)
                    instance = json.loads(bytes(response.body))["instance"]
                    self.assertEqual(instance["has_api_key"], bool(expected))
                    self.assertEqual(instance["api_key"], "********" if expected else "")

    def test_web_toggle_reconciles_only_the_selected_instance(self):
        from app.modules import media_proxy
        from app.repositories import media_proxy as repository
        from app.routes import media_proxy_api

        config = {
            "name": "Fixture proxy",
            "server_type": "jellyfin",
            "upstream_url": "http://127.0.0.1:8096",
            "api_key": "",
            "listen_host": "127.0.0.1",
        }
        target_id = repository.add_media_proxy_instance(**config, listen_port=18106)
        sibling_id = repository.add_media_proxy_instance(**config, listen_port=18107)
        target, sibling = MagicMock(), MagicMock()
        sibling.bind = ("127.0.0.1", 18108)
        sibling.task.done.return_value = False
        replacement = MagicMock()
        manager = media_proxy.MediaProxyManager()
        manager._runtimes = {target_id: target, sibling_id: sibling}
        request = Request({"type": "http", "app": SimpleNamespace(state=SimpleNamespace(
            background_services_enabled=True, media_proxy_manager=manager,
        ))})

        async def check():
            with (
                patch.object(media_proxy_api, "require_api_login"),
                patch.object(manager, "_stop_runtime", new=AsyncMock()) as stop,
                patch.object(manager, "_start_runtime", new=AsyncMock(return_value=replacement)) as start,
            ):
                disabled = await media_proxy_api.update_instance(
                    target_id, request, {**config, "listen_port": 18106, "enabled": False},
                )
                self.assertEqual(disabled.status_code, 200)
                self.assertEqual(json.loads(bytes(disabled.body))["runtime"]["stopped"], [target_id])
                self.assertIs(manager._runtimes[sibling_id], sibling)
                stop.assert_awaited_once_with(target)
                start.assert_not_awaited()

                refreshed = await manager.reconcile()
                self.assertEqual(refreshed["started"], [sibling_id])
                self.assertEqual(refreshed["stopped"], [sibling_id])
                self.assertIs(manager._runtimes[sibling_id], replacement)

        asyncio.run(check())

    def test_unavailable_configured_source_can_be_disabled_without_losing_bindings(self):
        from app.modules import media_proxy, media_server_profiles
        from app.repositories import media_proxy as repository
        from app.routes import media_proxy_api

        values = {
            "JELLYFIN_ENABLED": "true",
            "JELLYFIN_URL": "http://127.0.0.1:8096",
            "JELLYFIN_API_KEY": "profile-secret",
        }
        for index, (key, unavailable) in enumerate((
            ("JELLYFIN_ENABLED", "false"),
            ("JELLYFIN_URL", ""),
            ("JELLYFIN_API_KEY", ""),
        )):
            with self.subTest(unavailable=key):
                port = 18100 + index
                instance_id = repository.add_media_proxy_instance(
                    name="Configured source",
                    server_type="jellyfin",
                    config_source="configured:jellyfin",
                    upstream_url="",
                    api_key="",
                    listen_host="127.0.0.1",
                    listen_port=port,
                )
                with patch.object(media_server_profiles.config, "get", side_effect=lambda name, default="": values.get(name, default)):
                    binding = repository.create_media_proxy_binding(
                        instance_id=instance_id,
                        media_item_id="item",
                        media_source_id="source",
                        source_type="guangya",
                        guangya_file_id="file",
                    )
                manager = media_proxy.MediaProxyManager()
                runtime = media_proxy.ProxyRuntime(
                    instance_id=instance_id,
                    bind=("127.0.0.1", port),
                    server=MagicMock(), task=MagicMock(), sock=MagicMock(),
                    signed_urls=MagicMock(), app=MagicMock(),
                )
                manager._runtimes[instance_id] = runtime
                request = cast(Request, SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
                    background_services_enabled=True,
                    media_proxy_manager=manager,
                ))))
                body = {
                    "name": "Configured source",
                    "config_source": "configured:jellyfin",
                    "listen_host": "127.0.0.1",
                    "listen_port": port,
                    "enabled": False,
                }
                with (
                    patch.object(media_proxy_api, "require_api_login", return_value=None),
                    patch.object(
                        media_server_profiles.config,
                        "get",
                        side_effect=lambda name, default="", unavailable_key=key, value=unavailable:
                            value if name == unavailable_key else values.get(name, default),
                    ),
                    patch.object(manager, "_stop_runtime", new=AsyncMock()) as stop,
                ):
                    disabled = asyncio.run(media_proxy_api.update_instance(instance_id, request, body))
                    self.assertEqual(disabled.status_code, 200, bytes(disabled.body))
                    stopped = repository.get_media_proxy_instance(instance_id)
                    self.assertIsNotNone(stopped)
                    self.assertEqual(stopped["enabled"], 0)
                    self.assertEqual(stopped["status"], "stopped")
                    stop.assert_awaited_once_with(runtime)
                    self.assertNotIn(instance_id, manager.status())
                    self.assertEqual(
                        [row["id"] for row in repository.list_media_proxy_bindings(instance_id)],
                        [binding["id"]],
                    )
                    enabled = asyncio.run(media_proxy_api.update_instance(
                        instance_id, request, {**body, "enabled": True},
                    ))
                    self.assertEqual(enabled.status_code, 400)
                    current = repository.get_media_proxy_instance(instance_id)
                    self.assertIsNotNone(current)
                    self.assertEqual(current["enabled"], 0)


class MediaProxyProbeApiTests(unittest.TestCase):
    def test_probe_endpoint_rejects_html_with_success_status(self):
        from app.modules import media_proxy
        from app.routes import media_proxy_api

        real_client = httpx.AsyncClient

        def upstream(request):
            self.assertEqual(request.url.path, "/System/Info/Public")
            return httpx.Response(200, text="<html>fixture login page</html>")

        row = {"id": 7, "config_source": "custom", "server_type": "jellyfin",
               "upstream_url": "http://127.0.0.1:8096", "enabled": 1}
        with (
            patch.object(media_proxy_api, "require_api_login", return_value=None),
            patch("app.repositories.media_proxy.get_media_proxy_instance", return_value=row) as get_instance,
            patch.object(media_proxy.httpx, "AsyncClient", side_effect=lambda **kwargs: real_client(
                transport=httpx.MockTransport(upstream), **kwargs,
            )),
        ):
            response = asyncio.run(media_proxy_api.test_instance(7, cast(Request, SimpleNamespace())))

        get_instance.assert_called_once_with(7)
        payload = json.loads(bytes(response.body))
        self.assertEqual((response.status_code, payload["success"], payload["status_code"]), (502, False, 200))
        self.assertEqual(payload["error"], "上游未返回有效的媒体服务器系统信息")
        self.assertGreaterEqual(payload["elapsed_ms"], 0)

    def test_probe_endpoint_does_not_treat_login_redirect_as_success(self):
        from app.routes import media_proxy_api

        with (
            patch.object(media_proxy_api, "require_api_login", return_value=None),
            patch("app.repositories.media_proxy.get_media_proxy_instance", return_value={"id": 7}),
            patch.object(
                media_proxy_api, "probe_media_proxy_instance",
                new=AsyncMock(return_value={
                    "status_code": 302, "latency_ms": 37, "connection_status": "redirect_not_allowed",
                }),
            ),
        ):
            response = asyncio.run(media_proxy_api.test_instance(7, cast(Request, SimpleNamespace())))

        self.assertEqual(response.status_code, 502)
        payload = json.loads(bytes(response.body))
        self.assertFalse(payload["success"])
        self.assertEqual(payload["status_code"], 302)
        self.assertEqual(payload["elapsed_ms"], 37)
        self.assertIn("重定向", payload["error"])

    def test_probe_endpoint_reuses_pinned_service_and_preserves_contract(self):
        import json

        from app.routes import media_proxy_api

        row = {"id": 7, "config_source": "custom", "server_type": "jellyfin",
               "upstream_url": "http://127.0.0.1:8096"}
        with (
            patch.object(media_proxy_api, "require_api_login", return_value=None),
            patch("app.repositories.media_proxy.get_media_proxy_instance", return_value=row),
            patch.object(
                media_proxy_api, "probe_media_proxy_instance",
                new=AsyncMock(return_value={
                    "status_code": 200, "latency_ms": 37, "connection_status": "reachable",
                }),
            ) as probe,
        ):
            response = asyncio.run(media_proxy_api.test_instance(7, cast(Request, SimpleNamespace())))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            json.loads(bytes(response.body)),
            {"success": True, "status_code": 200, "elapsed_ms": 37},
        )
        probe.assert_awaited_once_with(row, timeout_seconds=10.0)

    def test_probe_endpoint_maps_oversize_upstream_to_stable_error(self):
        import json

        from app.routes import media_proxy_api

        with (
            patch.object(media_proxy_api, "require_api_login", return_value=None),
            patch("app.repositories.media_proxy.get_media_proxy_instance", return_value={"id": 7}),
            patch.object(
                media_proxy_api,
                "probe_media_proxy_instance",
                new=AsyncMock(side_effect=media_proxy_api.ProxyUpstreamBodyTooLarge()),
            ),
        ):
            response = asyncio.run(media_proxy_api.test_instance(7, cast(Request, SimpleNamespace())))

        self.assertEqual(response.status_code, 502)
        self.assertEqual(json.loads(bytes(response.body)), {"error": "上游响应过大"})


class MediaProxyLoggingBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_runtime_uvicorn_config_preserves_root_redaction_handlers(self):
        from app.modules import media_proxy

        row = {
            "id": 9,
            "listen_host": "127.0.0.1",
            "listen_port": 18099,
            "upstream_url": "http://127.0.0.1:8096",
        }
        fake_socket = MagicMock()
        fake_task = MagicMock()
        fake_task.done.return_value = False
        fake_server = MagicMock()
        with (
            patch.object(media_proxy, "resolve_proxy_instance", return_value=row),
            patch.object(media_proxy.socket, "socket", return_value=fake_socket),
            patch.object(media_proxy, "create_proxy_app", return_value=object()),
            patch.object(media_proxy.uvicorn, "Config", return_value=object()) as config,
            patch.object(media_proxy.uvicorn, "Server", return_value=fake_server),
            patch.object(media_proxy.asyncio, "create_task", return_value=fake_task),
            patch.object(media_proxy.asyncio, "sleep", new=AsyncMock()),
            patch("app.repositories.media_proxy.update_media_proxy_instance"),
        ):
            await media_proxy.MediaProxyManager()._start_runtime(row)

        self.assertIsNone(config.call_args.kwargs["log_config"])
        self.assertFalse(config.call_args.kwargs["access_log"])
        self.assertEqual(config.call_args.kwargs["lifespan"], "on")
        self.assertFalse(config.call_args.kwargs["proxy_headers"])
        self.assertEqual(config.call_args.kwargs["forwarded_allow_ips"], [])
        self.assertEqual(
            config.call_args.kwargs["ws_max_size"],
            media_proxy._proxy_websocket_message_limit(),
        )


    async def test_runtime_enables_proxy_headers_only_for_instance_cidrs(self):
        from app.modules import media_proxy

        row = {
            "id": 10,
            "listen_host": "127.0.0.1",
            "listen_port": 18100,
            "upstream_url": "http://127.0.0.1:8096",
            "trust_forwarded_headers": 1,
            "trusted_proxy_cidrs_json": (
                '["172.18.0.1/32","192.168.88.110/32"]'
            ),
        }
        fake_socket = MagicMock()
        fake_task = MagicMock()
        fake_task.done.return_value = False
        fake_server = MagicMock()
        with (
            patch.object(media_proxy, "resolve_proxy_instance", return_value=row),
            patch.object(media_proxy.socket, "socket", return_value=fake_socket),
            patch.object(media_proxy, "create_proxy_app", return_value=object()),
            patch.object(media_proxy.uvicorn, "Config", return_value=object()) as config,
            patch.object(media_proxy.uvicorn, "Server", return_value=fake_server),
            patch.object(media_proxy.asyncio, "create_task", return_value=fake_task),
            patch.object(media_proxy.asyncio, "sleep", new=AsyncMock()),
            patch("app.repositories.media_proxy.update_media_proxy_instance"),
        ):
            runtime = await media_proxy.MediaProxyManager()._start_runtime(row)

        self.assertTrue(config.call_args.kwargs["proxy_headers"])
        self.assertEqual(
            config.call_args.kwargs["forwarded_allow_ips"],
            ["172.18.0.1/32", "192.168.88.110/32"],
        )
        self.assertEqual(
            runtime.forwarding,
            (True, ("172.18.0.1/32", "192.168.88.110/32")),
        )


    async def test_runtime_start_rolls_back_when_status_persist_fails(self):
        from app.modules import media_proxy

        row = {
            "id": 11,
            "listen_host": "127.0.0.1",
            "listen_port": 18101,
            "upstream_url": "http://127.0.0.1:8096",
        }
        fake_socket = MagicMock()
        fake_task = MagicMock()
        fake_task.done.return_value = False
        fake_server = MagicMock()
        manager = media_proxy.MediaProxyManager()
        real_create_task = asyncio.create_task

        def create_task(coro, *, name=None):
            if name == "media-proxy-11":
                close = getattr(coro, "close", None)
                if callable(close):
                    close()
                return fake_task
            return real_create_task(coro, name=name)

        with (
            patch.object(media_proxy, "resolve_proxy_instance", return_value=row),
            patch.object(media_proxy.socket, "socket", return_value=fake_socket),
            patch.object(media_proxy, "create_proxy_app", return_value=object()),
            patch.object(media_proxy.uvicorn, "Config", return_value=object()),
            patch.object(media_proxy.uvicorn, "Server", return_value=fake_server),
            patch.object(media_proxy.asyncio, "create_task", side_effect=create_task),
            patch.object(media_proxy.asyncio, "sleep", new=AsyncMock()),
            patch("app.repositories.media_proxy.update_media_proxy_instance",
                side_effect=sqlite3.OperationalError("database is locked"),
            ),
            patch.object(manager, "_stop_runtime", new=AsyncMock()) as stop_runtime,
        ):
            with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
                await manager._start_runtime(row)

        stop_runtime.assert_awaited_once()
        assert stop_runtime.await_args is not None
        runtime = stop_runtime.await_args.args[0]
        self.assertEqual(runtime.instance_id, 11)
        self.assertIs(runtime.server, fake_server)
        self.assertIs(runtime.sock, fake_socket)
        self.assertIs(runtime.task, fake_task)
        self.assertEqual(manager._runtimes, {})


    async def test_runtime_start_cancellation_rolls_back_spawned_runtime(self):
        from app.modules import media_proxy

        row = {
            "id": 12,
            "listen_host": "127.0.0.1",
            "listen_port": 18102,
            "upstream_url": "http://127.0.0.1:8096",
        }
        fake_socket = MagicMock()
        fake_task = MagicMock()
        fake_task.done.return_value = False
        fake_server = MagicMock()
        manager = media_proxy.MediaProxyManager()
        real_create_task = asyncio.create_task

        def create_task(coro, *, name=None):
            if name == "media-proxy-12":
                close = getattr(coro, "close", None)
                if callable(close):
                    close()
                return fake_task
            return real_create_task(coro, name=name)

        with (
            patch.object(media_proxy, "resolve_proxy_instance", return_value=row),
            patch.object(media_proxy.socket, "socket", return_value=fake_socket),
            patch.object(media_proxy, "create_proxy_app", return_value=object()),
            patch.object(media_proxy.uvicorn, "Config", return_value=object()),
            patch.object(media_proxy.uvicorn, "Server", return_value=fake_server),
            patch.object(media_proxy.asyncio, "create_task", side_effect=create_task),
            patch.object(
                media_proxy.asyncio,
                "sleep",
                new=AsyncMock(side_effect=asyncio.CancelledError()),
            ),
            patch("app.repositories.media_proxy.update_media_proxy_instance"
            ) as update_status,
            patch.object(manager, "_stop_runtime", new=AsyncMock()) as stop_runtime,
        ):
            with self.assertRaises(asyncio.CancelledError):
                await manager._start_runtime(row)

        stop_runtime.assert_awaited_once()
        update_status.assert_not_called()
        assert stop_runtime.await_args is not None
        runtime = stop_runtime.await_args.args[0]
        self.assertEqual(runtime.instance_id, 12)
        self.assertIs(runtime.task, fake_task)
        self.assertEqual(manager._runtimes, {})


class MediaProxyManagerRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_reconcile_uses_effective_upstream_identity_for_custom_and_configured_profiles(
        self,
    ):
        from app.modules import media_proxy, media_server_profiles as profiles

        cases = (
            ("custom", {"upstream_url": "http://127.0.0.1:8097"}, {}, True),
            ("custom", {"upstream_url": "http://127.0.0.1:8096/base"}, {}, True),
            ("custom", {"server_type": "emby"}, {}, True),
            (
                "configured:jellyfin",
                {},
                {"JELLYFIN_URL": "http://127.0.0.1:8097/base"},
                True,
            ),
            ("configured:jellyfin", {"config_source": "configured:emby"}, {}, True),
            ("custom", {"config_source": "configured:jellyfin"}, {}, False),
        )
        for source, changed, changed_profile, should_restart in cases:
            with self.subTest(source=source, changed=changed, profile=changed_profile):
                row = {
                    "id": 9,
                    "enabled": 1,
                    "listen_host": "127.0.0.1",
                    "listen_port": 18099,
                    "server_type": "jellyfin",
                    "config_source": source,
                    "upstream_url": "http://127.0.0.1:8096",
                }
                values = {
                    "JELLYFIN_ENABLED": "true",
                    "JELLYFIN_URL": row["upstream_url"],
                    "JELLYFIN_API_KEY": "fixture-jellyfin",
                    "EMBY_ENABLED": "true",
                    "EMBY_URL": row["upstream_url"],
                    "EMBY_TOKEN": "fixture-emby",
                }
                with (
                    patch.object(
                        profiles.config,
                        "get_many",
                        side_effect=lambda keys: {key: values.get(key, "") for key in keys},
                    ),
                ):
                    app = media_proxy.create_proxy_app(profiles.resolve_proxy_instance(row))
                    task = MagicMock()
                    task.done.return_value = False
                    runtime = media_proxy.ProxyRuntime(
                        instance_id=9,
                        bind=("127.0.0.1", 18099),
                        server=MagicMock(),
                        task=task,
                        sock=MagicMock(),
                        signed_urls=MagicMock(),
                        app=app,
                    )
                    row.update(changed)
                    values.update(changed_profile)
                    effective = profiles.resolve_proxy_instance(row)
                    manager = media_proxy.MediaProxyManager()
                    manager._runtimes[9] = runtime
                    replacement = MagicMock()
                    with (
                        patch(
                            "app.repositories.media_proxy.list_media_proxy_instances",
                            return_value=[row],
                        ),
                        patch("app.repositories.media_proxy.update_media_proxy_instance"),
                        patch.object(manager, "_stop_runtime", new=AsyncMock()) as stop,
                        patch.object(
                            manager,
                            "_start_runtime",
                            new=AsyncMock(return_value=replacement),
                        ) as start,
                    ):
                        result = await manager.reconcile()
                    if should_restart:
                        stop.assert_awaited_once_with(runtime)
                        start.assert_awaited_once_with(effective)
                        self.assertIs(manager._runtimes[9], replacement)
                        self.assertEqual(
                            result, {"started": [9], "stopped": [9], "failed": {}}
                        )
                    else:
                        stop.assert_not_awaited()
                        start.assert_not_awaited()
                        self.assertIs(manager._runtimes[9], runtime)

    async def test_identity_change_stop_failure_preserves_old_app_until_cleanup_retry(self):
        from app.modules import media_proxy

        class FailOncePool:
            calls = 0

            async def aclose(self):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("simulated close failure")

        app = _runtime_app(9)
        pool = FailOncePool()
        app.state.upstream_client = pool
        server = SimpleNamespace(should_exit=False)

        async def serve():
            while not server.should_exit:
                await asyncio.sleep(0)

        task = asyncio.create_task(serve())
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        runtime = media_proxy.ProxyRuntime(
            instance_id=9,
            bind=("127.0.0.1", 18099),
            server=cast(media_proxy.uvicorn.Server, server),
            task=task,
            sock=MagicMock(),
            signed_urls=MagicMock(),
            app=app,
        )
        manager = media_proxy.MediaProxyManager()
        manager._runtimes[9] = runtime
        row = {
            "id": 9,
            "enabled": 1,
            "listen_host": "127.0.0.1",
            "listen_port": 18099,
            "upstream_url": "http://127.0.0.1:8097",
        }
        replacement = MagicMock()
        with (
            patch(
                "app.repositories.media_proxy.list_media_proxy_instances",
                return_value=[row],
            ),
            patch("app.repositories.media_proxy.update_media_proxy_instance"),
            patch.object(media_proxy, "_release_signed_url_cache"),
            patch.object(
                manager, "_start_runtime", new=AsyncMock(return_value=replacement)
            ) as start,
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated close failure"):
                await manager.reconcile()
            self.assertIs(manager._runtimes[9], runtime)
            self.assertFalse(app.state.playback_accepting)
            start.assert_not_awaited()
            result = await manager.reconcile()
        self.assertEqual(pool.calls, 2)
        self.assertIs(manager._runtimes[9], replacement)
        self.assertEqual(result["started"], [9])
        start.assert_awaited_once_with(media_proxy.resolve_proxy_instance(row))

    async def test_invalid_upstream_cannot_block_another_runtime_stopping(self):
        from app.modules import media_proxy

        bad = {"id": 9, "enabled": 1, "upstream_url": "http://127.0.0.1:8096/?invalid=1"}
        disabled = {"id": 10, "enabled": 0}
        manager = media_proxy.MediaProxyManager()
        first, second = MagicMock(), MagicMock()
        manager._runtimes = {9: first, 10: second}
        with patch("app.repositories.media_proxy.list_media_proxy_instances", return_value=[bad, disabled]), \
                patch("app.repositories.media_proxy.update_media_proxy_instance") as update, \
                patch.object(manager, "_stop_runtime", new=AsyncMock()) as stop, \
                patch.object(manager, "_start_runtime", new=AsyncMock()) as start:
            result = await manager.reconcile()
        self.assertEqual(manager._runtimes, {})
        self.assertEqual(stop.await_count, 2)
        self.assertEqual(result["stopped"], [9, 10])
        self.assertIn(9, result["failed"])
        self.assertTrue(any(call.args == (10, {"status": "stopped", "last_error": ""}) for call in update.call_args_list))
        start.assert_not_awaited()

    async def test_reconcile_restarts_a_runtime_whose_task_exited(self):
        from app.modules import media_proxy

        async def crash():
            raise RuntimeError("simulated proxy crash")

        failed_task = asyncio.create_task(crash())
        await asyncio.sleep(0)
        row = {
            "id": 9,
            "listen_host": "127.0.0.1",
            "listen_port": 18099,
            "upstream_url": "http://127.0.0.1:8096",
            "enabled": 1,
        }
        previous = media_proxy.ProxyRuntime(
            instance_id=9,
            bind=("127.0.0.1", 18099),
            server=MagicMock(),
            task=failed_task,
            sock=MagicMock(),
            signed_urls=MagicMock(),
            app=_runtime_app(9),
        )
        replacement = MagicMock()
        manager = media_proxy.MediaProxyManager()
        manager._runtimes[9] = previous
        with (
            patch("app.repositories.media_proxy.list_media_proxy_instances", return_value=[row]),
            patch("app.repositories.media_proxy.update_media_proxy_instance") as update,
            patch.object(media_proxy, "resolve_proxy_instance", return_value=row),
            patch.object(manager, "_stop_runtime", new=AsyncMock()) as stop,
            patch.object(manager, "_start_runtime", new=AsyncMock(return_value=replacement)) as start,
        ):
            result = await manager.reconcile()

        stop.assert_awaited_once_with(previous)
        start.assert_awaited_once_with(row)
        self.assertIs(manager._runtimes[9], replacement)
        self.assertEqual(result, {"started": [9], "stopped": [9], "failed": {}})
        self.assertTrue(any(
            call.args == (9, {"status": "error", "last_error": "媒体反代运行任务意外退出"})
            for call in update.call_args_list
        ))

    async def test_reconcile_restarts_same_bind_after_forwarding_config_changes(self):
        from app.modules import media_proxy

        row = {
            "id": 9,
            "listen_host": "127.0.0.1",
            "listen_port": 18099,
            "upstream_url": "http://127.0.0.1:8096",
            "enabled": 1,
            "trust_forwarded_headers": 1,
            "trusted_proxy_cidrs_json": '["172.18.0.1/32"]',
        }
        task = MagicMock()
        task.done.return_value = False
        previous = media_proxy.ProxyRuntime(
            instance_id=9,
            bind=("127.0.0.1", 18099),
            server=MagicMock(),
            task=task,
            sock=MagicMock(),
            signed_urls=MagicMock(),
            app=_runtime_app(9),
        )
        replacement = MagicMock()
        manager = media_proxy.MediaProxyManager()
        manager._runtimes[9] = previous
        events: list[str] = []

        async def stop_runtime(runtime):
            self.assertIs(runtime, previous)
            events.append("stop")

        async def start_runtime(runtime_row):
            self.assertIs(runtime_row, row)
            events.append("start")
            return replacement

        with (
            patch("app.repositories.media_proxy.list_media_proxy_instances", return_value=[row]),
            patch("app.repositories.media_proxy.update_media_proxy_instance"),
            patch.object(media_proxy, "resolve_proxy_instance", return_value=row),
            patch.object(manager, "_stop_runtime", side_effect=stop_runtime),
            patch.object(manager, "_start_runtime", side_effect=start_runtime),
        ):
            result = await manager.reconcile()

        self.assertEqual(events, ["stop", "start"])
        self.assertIs(manager._runtimes[9], replacement)
        self.assertEqual(result, {"started": [9], "stopped": [9], "failed": {}})

    async def test_reconcile_stop_failure_retains_runtime_and_does_not_start_replacement(
        self,
    ):
        from app.modules import media_proxy

        row = {
            "id": 9,
            "listen_host": "127.0.0.1",
            "listen_port": 18100,
            "upstream_url": "http://127.0.0.1:8096",
            "enabled": 1,
        }
        task = MagicMock()
        task.done.return_value = False
        previous = media_proxy.ProxyRuntime(
            instance_id=9,
            bind=("127.0.0.1", 18099),
            server=MagicMock(),
            task=task,
            sock=MagicMock(),
            signed_urls=MagicMock(),
            app=_runtime_app(9),
        )
        manager = media_proxy.MediaProxyManager()
        manager._runtimes[9] = previous

        with (
            patch("app.repositories.media_proxy.list_media_proxy_instances", return_value=[row]),
            patch.object(media_proxy, "resolve_proxy_instance", return_value=row),
            patch.object(
                manager,
                "_stop_runtime",
                new=AsyncMock(side_effect=RuntimeError("client close failed")),
            ) as stop,
            patch.object(manager, "_start_runtime", new=AsyncMock()) as start,
        ):
            with self.assertRaisesRegex(RuntimeError, "client close failed"):
                await manager.reconcile()

        stop.assert_awaited_once_with(previous)
        start.assert_not_awaited()
        self.assertIs(manager._runtimes[9], previous)

    async def test_restart_stop_failure_retains_runtime_and_does_not_start_replacement(
        self,
    ):
        from app.modules import media_proxy

        row = {
            "id": 9,
            "listen_host": "127.0.0.1",
            "listen_port": 18099,
            "upstream_url": "http://127.0.0.1:8096",
            "enabled": 1,
        }
        task = MagicMock()
        task.done.return_value = False
        previous = media_proxy.ProxyRuntime(
            instance_id=9,
            bind=("127.0.0.1", 18099),
            server=MagicMock(),
            task=task,
            sock=MagicMock(),
            signed_urls=MagicMock(),
            app=_runtime_app(9),
        )
        manager = media_proxy.MediaProxyManager()
        manager._runtimes[9] = previous

        with (
            patch("app.repositories.media_proxy.get_media_proxy_instance", return_value=row),
            patch.object(media_proxy, "resolve_proxy_instance", return_value=row),
            patch.object(
                manager,
                "_stop_runtime",
                new=AsyncMock(side_effect=RuntimeError("client close failed")),
            ) as stop,
            patch.object(manager, "_start_runtime", new=AsyncMock()) as start,
        ):
            with self.assertRaisesRegex(RuntimeError, "client close failed"):
                await manager.restart_instance(9)

        stop.assert_awaited_once_with(previous)
        start.assert_not_awaited()
        self.assertIs(manager._runtimes[9], previous)

    async def test_reconcile_offloads_sqlite_work_from_event_loop(self):
        from app.modules import media_proxy

        loop_thread = threading.get_ident()
        worker_threads: list[int] = []
        ticker_ran = asyncio.Event()

        def slow_list_instances():
            worker_threads.append(threading.get_ident())
            time.sleep(0.05)
            return []

        async def ticker() -> None:
            await asyncio.sleep(0.005)
            ticker_ran.set()

        manager = media_proxy.MediaProxyManager()
        with patch("app.repositories.media_proxy.list_media_proxy_instances",
            side_effect=slow_list_instances,
        ):
            result, _ = await asyncio.gather(manager.reconcile(), ticker())

        self.assertTrue(ticker_ran.is_set())
        self.assertEqual(result, {"started": [], "stopped": [], "failed": {}})
        self.assertEqual(len(worker_threads), 1)
        self.assertNotEqual(worker_threads[0], loop_thread)

    async def test_client_authorization_offloads_dns_resolution(self):
        from app.modules import media_proxy

        loop_thread = threading.get_ident()
        resolver_threads: list[int] = []
        ticker_ran = asyncio.Event()

        def slow_pin(_upstream, _path):
            resolver_threads.append(threading.get_ident())
            time.sleep(0.05)
            return SimpleNamespace(
                connect_url="http://127.0.0.1:8096/Users/Me",
                host_header="media.invalid:8096",
                sni_hostname="media.invalid",
                addresses=("127.0.0.1",),
            )

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

            def build_request(self, *_args, **_kwargs):
                return object()

            async def send(self, _request, *, stream=False):
                return httpx.Response(200, json={"Id": "fixture-user"})

        async def ticker() -> None:
            await asyncio.sleep(0.005)
            ticker_ran.set()

        request = SimpleNamespace(
            headers={"X-Emby-Token": "user-token"},
            query_params={},
        )
        instance = {"id": 9, "upstream_url": "http://media.invalid:8096"}
        with (
            patch.object(media_proxy, "_pin_upstream_target", side_effect=slow_pin),
            patch.object(media_proxy.httpx, "AsyncClient", return_value=FakeClient()),
        ):
            authorized, _ = await asyncio.gather(
                media_proxy._client_is_authorized(instance, cast(Request, request)),
                ticker(),
            )

        self.assertTrue(authorized)
        self.assertTrue(ticker_ran.is_set())
        self.assertEqual(len(resolver_threads), 1)
        self.assertNotEqual(resolver_threads[0], loop_thread)

    def test_request_reconcile_observes_threadsafe_future_failure(self):
        from app.modules import media_proxy

        manager = media_proxy.MediaProxyManager()
        manager._loop = MagicMock()
        manager._loop.is_closed.return_value = False
        manager._loop.is_running.return_value = True
        future = concurrent.futures.Future()

        def schedule(coroutine, _loop):
            coroutine.close()
            return future

        with patch.object(
            media_proxy.asyncio, "run_coroutine_threadsafe", side_effect=schedule
        ), patch.object(media_proxy.logger, "warning") as warning:
            manager.request_reconcile()
            future.set_exception(RuntimeError("simulated reconcile failure"))

        warning.assert_called_once_with(
            "媒体反代热重载失败 type=%s", "RuntimeError"
        )

    def test_request_restart_returns_the_scheduled_result_future(self):
        from app.modules import media_proxy

        manager = media_proxy.MediaProxyManager()
        manager._loop = MagicMock()
        manager._loop.is_closed.return_value = False
        manager._loop.is_running.return_value = True
        future = concurrent.futures.Future()

        def schedule(coroutine, _loop):
            coroutine.close()
            return future

        with patch.object(
            media_proxy.asyncio, "run_coroutine_threadsafe", side_effect=schedule
        ):
            returned = manager.request_restart(9)

        self.assertIs(returned, future)
        future.set_result({"restarted": True, "reason": ""})

    def test_request_restart_future_waits_for_real_event_loop_thread(self):
        from app.modules import media_proxy

        manager = media_proxy.MediaProxyManager()
        loop = asyncio.new_event_loop()
        loop_ready = threading.Event()
        executed_threads = []

        def run_loop():
            asyncio.set_event_loop(loop)
            loop.call_soon(loop_ready.set)
            loop.run_forever()
            loop.close()

        worker = threading.Thread(target=run_loop, name="media-proxy-test-loop")
        worker.start()
        try:
            self.assertTrue(loop_ready.wait(1))
            manager._loop = loop

            async def restart_instance(instance_id):
                executed_threads.append(threading.current_thread())
                await asyncio.sleep(0.01)
                return {"restarted": instance_id == 9, "reason": ""}

            with patch.object(manager, "restart_instance", new=restart_instance):
                future = manager.request_restart(9)
                assert future is not None
                self.assertEqual(future.result(timeout=1), {
                    "restarted": True, "reason": "",
                })

            self.assertEqual(executed_threads, [worker])
        finally:
            if loop.is_running():
                loop.call_soon_threadsafe(loop.stop)
            worker.join(timeout=1)
            self.assertFalse(worker.is_alive())

    def test_threadsafe_submission_failure_closes_unscheduled_coroutines(self):
        from app.modules import media_proxy

        manager = media_proxy.MediaProxyManager()
        manager._loop = MagicMock()
        manager._loop.is_closed.return_value = False
        manager._loop.is_running.return_value = True
        reconcile = MagicMock()
        restart = MagicMock()

        with patch.object(
            manager, "reconcile", new=MagicMock(return_value=reconcile)
        ), patch.object(
            manager, "restart_instance", new=MagicMock(return_value=restart)
        ), patch.object(
            media_proxy.asyncio,
            "run_coroutine_threadsafe",
            side_effect=RuntimeError("Event loop is closed"),
        ):
            self.assertFalse(manager.request_reconcile())
            self.assertIsNone(manager.request_restart(9))

        reconcile.close.assert_called_once_with()
        restart.close.assert_called_once_with()

    async def test_upstream_client_retains_failed_handle_for_retry(self):
        from app.modules import media_proxy

        class Client:
            def __init__(self, *, fail_once: bool):
                self.fail_once = fail_once
                self.close_calls = 0

            async def aclose(self):
                self.close_calls += 1
                if self.fail_once and self.close_calls == 1:
                    raise RuntimeError("simulated close failure")

        pool = media_proxy._UpstreamClient()
        failed = Client(fail_once=True)
        pool._client = cast(httpx.AsyncClient, failed)

        with self.assertRaisesRegex(RuntimeError, "simulated close failure"):
            await pool.aclose()
        self.assertIs(pool._client, failed)

        await pool.aclose()
        self.assertIsNone(pool._client)
        await pool.aclose()
        self.assertEqual(failed.close_calls, 2)

    async def test_stop_runtime_retries_pool_retained_by_lifespan_failure(self):
        from app.modules import media_proxy

        class FailOnceClient:
            def __init__(self):
                self.close_calls = 0

            async def aclose(self):
                self.close_calls += 1
                if self.close_calls == 1:
                    raise RuntimeError("simulated close failure")

        pool = media_proxy._UpstreamClient()
        client = FailOnceClient()
        pool._client = cast(httpx.AsyncClient, client)
        with self.assertRaises(RuntimeError):
            await pool.aclose()

        task = asyncio.create_task(asyncio.sleep(0))
        await task
        runtime = media_proxy.ProxyRuntime(
            instance_id=12,
            bind=("127.0.0.1", 18102),
            server=MagicMock(),
            task=task,
            sock=MagicMock(),
            signed_urls=MagicMock(),
            app=_runtime_app(12, pool=pool),
        )
        with patch.object(media_proxy, "_release_signed_url_cache"):
            await media_proxy.MediaProxyManager._stop_runtime(runtime)

        self.assertEqual(client.close_calls, 2)
        self.assertIsNone(pool._client)


    async def test_stop_runtime_cancellation_still_closes_upstream_pool(self):
        from app.modules import media_proxy

        class ObservablePool:
            def __init__(self):
                self.closed = False

            async def aclose(self):
                await asyncio.sleep(0)
                self.closed = True

        pool = ObservablePool()
        runtime_task = asyncio.create_task(asyncio.Event().wait())
        runtime = media_proxy.ProxyRuntime(
            instance_id=14,
            bind=("127.0.0.1", 18104),
            server=MagicMock(),
            task=runtime_task,
            sock=MagicMock(),
            signed_urls=MagicMock(),
            app=_runtime_app(14, pool=cast(_UpstreamClient, pool)),
        )
        with patch.object(media_proxy, "_release_signed_url_cache"):
            stop_task = asyncio.create_task(
                media_proxy.MediaProxyManager._stop_runtime(runtime)
            )
            await asyncio.sleep(0)
            stop_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await stop_task

        self.assertTrue(pool.closed)
        self.assertTrue(runtime_task.done())
        cast(Mock, runtime.sock.close).assert_called_once_with()

    async def test_manager_stop_removes_runtime_whose_server_task_was_cancelled(self):
        from app.modules import media_proxy

        class ObservablePool:
            def __init__(self):
                self.closed = False

            async def aclose(self):
                self.closed = True

        manager = media_proxy.MediaProxyManager()
        pool = ObservablePool()
        runtime_task = asyncio.create_task(asyncio.Event().wait())
        runtime_task.cancel()
        await asyncio.gather(runtime_task, return_exceptions=True)
        runtime = media_proxy.ProxyRuntime(
            instance_id=16,
            bind=("127.0.0.1", 18106),
            server=MagicMock(),
            task=runtime_task,
            sock=MagicMock(),
            signed_urls=MagicMock(),
            app=_runtime_app(16, pool=cast(_UpstreamClient, pool)),
        )
        manager._runtimes = {16: runtime}

        with patch.object(media_proxy, "_release_signed_url_cache"):
            await manager.stop()

        self.assertTrue(pool.closed)
        self.assertEqual(manager._runtimes, {})
        cast(Mock, runtime.sock.close).assert_called_once_with()

    async def test_manager_stop_retains_failed_runtime_for_retry(self):
        from app.modules import media_proxy

        manager = media_proxy.MediaProxyManager()
        runtime = media_proxy.ProxyRuntime(
            instance_id=13,
            bind=("127.0.0.1", 18103),
            server=MagicMock(),
            task=MagicMock(),
            sock=MagicMock(),
            signed_urls=MagicMock(),
            app=_runtime_app(13),
        )
        manager._runtimes = {13: runtime}

        with patch.object(
            manager,
            "_stop_runtime",
            new=AsyncMock(side_effect=[RuntimeError("simulated close failure"), None]),
        ) as stop_runtime:
            with self.assertRaisesRegex(RuntimeError, "1 个媒体反代实例关闭失败"):
                await manager.stop()
            self.assertEqual(manager._runtimes, {13: runtime})

            await manager.stop()

        self.assertEqual(manager._runtimes, {})
        self.assertEqual(stop_runtime.await_count, 2)

    async def test_manager_stop_cancellation_cleans_all_snapshotted_runtimes(self):
        from app.modules import media_proxy

        manager = media_proxy.MediaProxyManager()
        started: set[int] = set()
        finished: set[int] = set()
        release = asyncio.Event()

        def runtime(instance_id: int):
            return media_proxy.ProxyRuntime(
                instance_id=instance_id,
                bind=("127.0.0.1", 18090 + instance_id),
                server=MagicMock(),
                task=MagicMock(),
                sock=MagicMock(),
                signed_urls=MagicMock(),
                app=_runtime_app(instance_id),
            )

        first, second = runtime(1), runtime(2)
        manager._runtimes = {1: first, 2: second}

        async def slow_stop(item):
            started.add(item.instance_id)
            try:
                await release.wait()
            finally:
                finished.add(item.instance_id)

        with patch.object(manager, "_stop_runtime", side_effect=slow_stop):
            stop_task = asyncio.create_task(manager.stop())
            for _ in range(20):
                if started == {1, 2}:
                    break
                await asyncio.sleep(0)
            self.assertEqual(started, {1, 2})
            stop_task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(stop_task.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await stop_task

        self.assertEqual(finished, {1, 2})
        self.assertEqual(manager._runtimes, {})

    async def test_manager_stop_cancellation_retains_runtime_when_cleanup_fails(self):
        from app.modules import media_proxy

        class BlockingFailingPool:
            def __init__(self):
                self.started = asyncio.Event()
                self.release = asyncio.Event()

            async def aclose(self):
                self.started.set()
                await self.release.wait()
                raise RuntimeError("simulated close failure")

        manager = media_proxy.MediaProxyManager()
        pool = BlockingFailingPool()
        runtime_task = asyncio.create_task(asyncio.sleep(0))
        await runtime_task
        runtime = media_proxy.ProxyRuntime(
            instance_id=15,
            bind=("127.0.0.1", 18105),
            server=MagicMock(),
            task=runtime_task,
            sock=MagicMock(),
            signed_urls=MagicMock(),
            app=_runtime_app(15, pool=cast(_UpstreamClient, pool)),
        )
        manager._runtimes = {15: runtime}

        with patch.object(media_proxy, "_release_signed_url_cache"):
            stop_task = asyncio.create_task(manager.stop())
            await pool.started.wait()
            stop_task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(stop_task.done())
            pool.release.set()
            with self.assertRaises(asyncio.CancelledError):
                await stop_task

        self.assertEqual(manager._runtimes, {15: runtime})

    async def test_shutdown_fences_concurrent_reconcile_and_clears_runtime(self):
        from app.modules import media_proxy

        manager = media_proxy.MediaProxyManager()
        manager._loop = asyncio.get_running_loop()
        runtime = media_proxy.ProxyRuntime(
            instance_id=7,
            bind=("127.0.0.1", 18097),
            server=MagicMock(),
            task=MagicMock(),
            sock=MagicMock(),
            signed_urls=MagicMock(),
            app=_runtime_app(7),
        )
        manager._runtimes = {7: runtime}
        stop_started = asyncio.Event()
        release = asyncio.Event()

        async def slow_stop(_runtime):
            stop_started.set()
            await release.wait()

        with patch.object(manager, "_stop_runtime", side_effect=slow_stop), patch("app.repositories.media_proxy.list_media_proxy_instances"
        ) as list_instances:
            stop_task = asyncio.create_task(manager.stop())
            await stop_started.wait()
            self.assertTrue(manager._stopping)
            self.assertFalse(manager.request_reconcile())
            reconcile_task = asyncio.create_task(manager.reconcile())
            await asyncio.sleep(0)
            self.assertFalse(reconcile_task.done())
            release.set()
            await stop_task
            result = await reconcile_task

        self.assertEqual(result, {"started": [], "stopped": [], "failed": {}})
        self.assertEqual(manager._runtimes, {})
        self.assertIsNone(manager._loop)
        list_instances.assert_not_called()

    async def test_stop_runtime_consumes_an_already_failed_task(self):
        from app.modules import media_proxy

        async def crash():
            raise RuntimeError("simulated proxy crash")

        failed_task = asyncio.create_task(crash())
        await asyncio.sleep(0)
        runtime = media_proxy.ProxyRuntime(
            instance_id=9,
            bind=("127.0.0.1", 18099),
            server=MagicMock(),
            task=failed_task,
            sock=MagicMock(),
            signed_urls=MagicMock(),
            app=_runtime_app(9),
        )
        with patch.object(media_proxy, "_release_signed_url_cache"):
            await media_proxy.MediaProxyManager._stop_runtime(runtime)
        cast(Mock, runtime.sock.close).assert_called_once_with()


class MediaProxyRuntimeProfileTests(unittest.TestCase):
    def test_runtime_resolves_configured_upstream(self):
        import app.modules.media_server_profiles as profiles
        from app.modules import media_proxy

        row = {
            "id": 9,
            "config_source": "configured:jellyfin",
            "server_type": "jellyfin",
            "upstream_url": "http://stale.invalid",
            "api_key": "",
            "listen_host": "127.0.0.1",
            "listen_port": 18099,
            "enabled": 1,
        }
        values = {
            "JELLYFIN_URL": "http://127.0.0.1:8096",
            "JELLYFIN_API_KEY": "current-key",
            "JELLYFIN_ENABLED": "true",
        }
        with patch("app.repositories.media_proxy.get_media_proxy_instance", return_value=row), \
             patch.object(profiles.config, "get", side_effect=lambda key, default="": values.get(key, default)), \
             patch.object(profiles.config, "get_bool", return_value=True):
            app = media_proxy.create_proxy_app(profiles.resolve_proxy_instance(row))
            resolved = media_proxy._resolved_instance(app)
        assert resolved is not None
        self.assertEqual(resolved["upstream_url"], "http://127.0.0.1:8096")
        self.assertEqual(resolved["api_key"], "current-key")

    def test_runtime_preserves_client_auth_boundary_instead_of_exposing_server_key(self):
        from app.modules import media_proxy

        request = type(
            "Request",
            (),
            {"headers": {}, "query_params": {}},
        )()
        self.assertEqual(media_proxy._upstream_request_headers(request), {})

        authenticated = type(
            "Request",
            (),
            {
                "headers": {"X-MediaBrowser-Token": "user-token"},
                "query_params": {},
            },
        )()
        self.assertEqual(
            media_proxy._upstream_request_headers(authenticated)["X-MediaBrowser-Token"],
            "user-token",
        )


class LocalPlaybackPassthroughTests(unittest.TestCase):
    def test_legacy_local_binding_does_not_rewrite_playback_info(self):
        import copy

        from app.modules import media_proxy

        source = {
            "Id": "local-source",
            "Path": "/media/Movies/example.mkv",
            "SupportsDirectPlay": False,
            "SupportsDirectStream": False,
            "SupportsTranscoding": True,
            "TranscodingUrl": "/Videos/item/master.m3u8",
        }
        payload = {"MediaSources": [copy.deepcopy(source)]}
        binding = {
            "id": 31,
            "instance_id": 7,
            "media_item_id": "item-local",
            "media_source_id": "local-source",
            "source_type": "local",
            "guangya_file_id": "",
            "local_relative_path": "Movies/example.mkv",
            "enabled": 1,
        }
        with patch(
            "app.repositories.media_proxy.get_media_proxy_binding", return_value=binding
        ):
            rewritten, changed = media_proxy.rewrite_playback_info(
                payload,
                7,
                "item-local",
                upstream_identity="fixture-upstream",
                dynamic_mappings=media_proxy.DynamicGuangYaMappings(),
                item_level_scopes=media_proxy.ItemLevelBindingScopes(),
                playback_grants=media_proxy.PlaybackGrantRegistry(),
            )
        self.assertFalse(changed)
        self.assertEqual(rewritten["MediaSources"][0], source)

    def test_local_binding_creation_is_rejected(self):
        from app.routes.media_proxy_api import _validated_binding

        payload, error = _validated_binding(
            {
                "media_item_id": "item-local",
                "source_type": "local",
                "local_relative_path": "Movies/example.mkv",
            },
            {"local_root": "/media"},
        )
        self.assertIsNone(payload)
        self.assertEqual(error, "本地媒体由 Jellyfin/Emby 处理，不再支持本地绑定")

class MediaProxyTemplateTests(unittest.TestCase):
    def test_proxy_page_uses_configured_profiles_and_instance_playback_mapping(self):
        template = Path("app/templates/media_proxy.html").read_text(encoding="utf-8")
        self.assertIn("已配置媒体服务器", template)
        self.assertIn("手动播放映射", template)
        self.assertIn("本地播放透传上游", template)
        self.assertIn("/api/media-proxy/profiles", template)
        self.assertNotIn("本地媒体根目录", template)
        self.assertNotIn("本地相对路径", template)
        self.assertNotIn("一期边界", template)
        self.assertNotIn("本地单段 Range/HEAD", template)

    def test_proxy_instance_modal_exposes_scoped_forwarded_header_trust(self):
        template = Path("app/templates/media_proxy.html").read_text(encoding="utf-8")
        css = Path("app/static/css/main.css").read_text(encoding="utf-8")

        self.assertIn('class="proxy-config-details proxy-custom-upstream"', template)
        self.assertIn('class="proxy-config-details proxy-forwarded-trust"', template)
        self.assertIn('id="proxyForwardedDetails"', template)
        self.assertIn('id="proxyTrustForwardedHeaders"', template)
        self.assertIn('id="proxyTrustedProxyCidrs"', template)
        self.assertIn("trust_forwarded_headers", template)
        self.assertIn("trusted_proxy_cidrs", template)
        self.assertIn(".proxy-config-details", css)
        self.assertIn(".proxy-config-details-body .form-group", css)
        self.assertIn(".proxy-trusted-cidrs-input", css)
        base = Path("app/templates/base.html").read_text(encoding="utf-8")
        self.assertIn("static_url('css/main.css')", base)

    def test_proxy_playback_latency_is_split_by_stage_without_extra_columns(self):
        template = Path("app/templates/media_proxy.html").read_text(encoding="utf-8")
        css = Path("app/static/css/main.css").read_text(encoding="utf-8")

        self.assertIn("average_redirect_latency_ms", template)
        self.assertIn("average_playback_info_latency_ms", template)
        self.assertIn("internal_latency_ms", template)
        self.assertIn("302 平均", template)
        self.assertIn("上游阶段", template)
        self.assertIn("proxy-session-latency-detail", template)
        self.assertIn("直链快速复用", template)
        self.assertNotIn("302 直链快速复用", template)
        self.assertIn(".proxy-session-latency-detail", css)
        self.assertIn("min-height: 54px", css)

    def test_mobile_session_identity_is_not_squeezed_by_latency_labels(self):
        css = Path("app/static/css/main.css").read_text(encoding="utf-8")
        self.assertIn(
            ".proxy-session-identity { grid-column: 2 / -1; grid-row: 1; padding-right: 30px; }",
            css,
        )

    def test_proxy_async_regions_reserve_stable_space(self):
        css = Path("app/static/css/main.css").read_text(encoding="utf-8")
        self.assertIn(".proxy-profile-grid", css)
        self.assertIn("min-height:", css[css.index(".proxy-profile-grid"):])
        self.assertIn(".proxy-instance-list", css)
        self.assertIn(".media-config-modal[hidden]", css)


@unittest.skipUnless(shutil.which("node"), "Node.js 不可用")
class MediaProxyRecordDisplayJavaScriptTests(unittest.TestCase):
    template_path = Path("app/templates/media_proxy.html")

    @classmethod
    def setUpClass(cls) -> None:
        cls.template = cls.template_path.read_text(encoding="utf-8")

    @classmethod
    def _function(cls, name: str, next_name: str) -> str:
        start = cls.template.index(f"    function {name}(")
        end = cls.template.index(f"\n    function {next_name}(", start)
        return cls.template[start:end]

    def _evaluate(self, expression: str):
        functions = "\n".join((
            self._function("sourceBadge", "proxySessionSourceBadge"),
            self._function("proxySessionSourceBadge", "statusBadge"),
            self._function("proxyRecordLatency", "proxyRecordMarkup"),
            self._function("proxySessionLatency", "proxySessionMarkup"),
        ))
        script = f"{functions}\nconsole.log(JSON.stringify({expression}));"
        result = subprocess.run(
            ["node", "-e", script],
            check=True,
            capture_output=True,
            text=True,
            timeout=20,
        )
        return json.loads(result.stdout)

    def test_full_page_inline_scripts_parse_including_card_markup(self):
        import re

        scripts = re.findall(r"<script[^>]*>(.*?)</script>", self.template, re.DOTALL)
        self.assertTrue(scripts)
        for script in scripts:
            result = subprocess.run(
                ["node", "--check"], input=script, text=True,
                capture_output=True, timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_badges_use_request_evidence_and_keep_mixed_session_evidence(self):
        actual = self._evaluate(
            "({records:["
            "sourceBadge({source:'guangya',route_class:'guangya_direct',method:'GET',status_code:302})[1],"
            "sourceBadge({source:'guangya',route_class:'guangya_direct',method:'GET',status_code:206})[1],"
            "sourceBadge({source:'guangya',route_class:'guangya_direct',method:'HEAD',status_code:206})[1],"
            "sourceBadge({source:'guangya',route_class:'guangya_direct',method:'HEAD',status_code:302})[1],"
            "sourceBadge({source:'guangya',route_class:'stream',method:'GET',status_code:200})[1]],"
            "sessions:["
            "proxySessionSourceBadge({redirect_request_count:1,relay_request_count:1,head_probe_request_count:1,last_source:'upstream'})[1],"
            "proxySessionSourceBadge({redirect_request_count:0,relay_request_count:1,head_probe_request_count:0,last_source:'upstream'})[1],"
            "proxySessionSourceBadge({redirect_request_count:0,relay_request_count:0,head_probe_request_count:1,last_source:'guangya'})[1],"
            "proxySessionSourceBadge({redirect_request_count:0,relay_request_count:0,head_probe_request_count:0,last_source:'guangya'})[1],"
            "proxySessionSourceBadge({redirect_request_count:0,relay_request_count:0,head_probe_request_count:0,last_source:'upstream'})[1]]})"
        )
        self.assertEqual(actual["records"], [
            "云盘直连（302）", "MF 转发", "HEAD 探测", "HEAD 探测", "光鸭云盘（方式未知）",
        ])
        self.assertEqual(actual["sessions"], [
            "直连 + MF 转发 + 探测", "MF 转发", "HEAD 探测", "光鸭云盘（方式未知）", "上游",
        ])

    def test_relay_latency_is_separate_from_redirect_and_not_full_download_time(self):
        actual = self._evaluate(
            "({record:proxyRecordLatency({route_class:'guangya_direct',method:'GET',status_code:206,"
            "source:'guangya',total_latency_ms:90}),"
            "mixed:proxySessionLatency({average_total_latency_ms:30,max_total_latency_ms:100,"
            "redirect_request_count:1,average_redirect_latency_ms:55,relay_request_count:1,"
            "average_relay_latency_ms:90,playback_info_request_count:2,"
            "average_playback_info_latency_ms:12,head_probe_request_count:1}),"
            "relay:proxySessionLatency({average_total_latency_ms:90,max_total_latency_ms:90,"
            "redirect_request_count:0,relay_request_count:1,average_relay_latency_ms:90})})"
        )
        self.assertEqual(actual["record"]["meta"], "转发响应头")
        self.assertIn("不代表整个媒体下载时间", actual["record"]["title"])
        self.assertEqual(actual["mixed"]["value"], 55)
        self.assertIn("302 平均 · 全链峰值 100", actual["mixed"]["label"])
        self.assertIn("MF 转发 90 ms", actual["mixed"]["detail"])
        self.assertIn("非整段下载", actual["mixed"]["title"])
        self.assertIn("全链峰值 100 ms", actual["mixed"]["title"])
        self.assertEqual(actual["relay"]["value"], 90)
        self.assertIn("转发响应头平均 · 全链峰值 90", actual["relay"]["label"])


class MediaProxySessionEvidenceAggregationTests(IsolatedDatabaseTestCase):
    def test_session_aggregates_get_relay_without_counting_head_or_last_source(self):
        from app.repositories import media_proxy

        instance_id = media_proxy.add_media_proxy_instance(
            name="聚合测试",
            server_type="jellyfin",
            upstream_url="http://127.0.0.1:8096",
            api_key="",
            listen_host="127.0.0.1",
            listen_port=18180,
        )

        def record(*, method, status, route, source, latency):
            return media_proxy.record_media_proxy_playback_attempt(
                instance_id=instance_id,
                route_class=route,
                method=method,
                status_code=status,
                source=source,
                total_latency_ms=latency,
                playback_session_key="mixed-session",
            )

        record(method="GET", status=206, route="guangya_direct", source="guangya", latency=90)
        record(method="HEAD", status=206, route="guangya_direct", source="guangya", latency=700)
        record(method="HEAD", status=302, route="guangya_direct", source="guangya", latency=800)
        record(method="GET", status=302, route="guangya_direct", source="guangya", latency=50)
        record(method="GET", status=200, route="stream", source="upstream", latency=80)

        result = media_proxy.list_media_proxy_playback_sessions(page_size=10)
        self.assertEqual(len(result["items"]), 1)
        session = result["items"][0]
        self.assertEqual(session["last_source"], "upstream")
        self.assertEqual(session["relay_request_count"], 1)
        self.assertEqual(session["average_relay_latency_ms"], 90)
        self.assertEqual(session["redirect_request_count"], 1)
        self.assertEqual(session["average_redirect_latency_ms"], 50)
        self.assertEqual(session["head_probe_request_count"], 2)
