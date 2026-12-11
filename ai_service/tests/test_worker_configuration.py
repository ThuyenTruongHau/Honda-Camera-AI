import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from core.config import Settings
from services.cluster_runtime import ClusterAIService


class WorkerConfigurationTests(unittest.IsolatedAsyncioTestCase):
    def settings(self, **values):
        return Settings(_env_file=None, worker_id="AI-01", **values)

    async def test_cluster_settings_and_http_clients_need_only_worker_id(self):
        settings = self.settings()
        service = ClusterAIService(settings)
        context = Mock()
        manager = context.Manager.return_value
        manager.dict.side_effect = dict
        service.ctx = context
        # Exercise actual HTTP client setup without starting GPU/capture children.
        with patch.object(service, "_spawn_capture"), patch.object(service, "_spawn_detector"):
            try:
                await service._start()
                self.assertEqual(service.config["worker_id"], "AI-01")
                self.assertNotIn("authorization", service.client.headers)
                self.assertNotIn("authorization", service.data_client.headers)
            finally:
                await service._stop()

    async def test_empty_worker_id_still_rejected(self):
        with self.assertRaisesRegex(ValueError, "requires WORKER_ID"):
            Settings(_env_file=None, worker_id=" ")

    async def test_missing_worker_id_is_rejected(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(ValueError, "worker_id"):
                Settings(_env_file=None)

    async def test_reload_is_rejected_without_a_mode_switch(self):
        with self.assertRaisesRegex(ValueError, "APP_DEBUG=false"):
            self.settings(app_debug=True)


class RuntimeLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_service_starts_and_stops_without_database_dependencies(self):
        import main
        settings = Settings(_env_file=None, worker_id="test")
        service = SimpleNamespace(start=AsyncMock(), stop=AsyncMock())
        with patch.dict(sys.modules, {"motor": None, "motor.motor_asyncio": None, "pymongo": None}), \
                patch.object(main, "Settings", return_value=settings), \
                patch.object(main, "ClusterAIService", return_value=service) as create_service:
            async with main.lifespan(main.app):
                self.assertIs(main.app.state.ai_service, service)
                service.start.assert_awaited_once_with()
                service.stop.assert_not_awaited()
            create_service.assert_called_once_with(settings)
            service.stop.assert_awaited_once_with()

    async def test_failed_start_still_stops_the_runtime(self):
        import main
        settings = Settings(_env_file=None, worker_id="test")
        service = SimpleNamespace(start=AsyncMock(side_effect=RuntimeError("runtime failed")), stop=AsyncMock())
        with patch.object(main, "Settings", return_value=settings), \
                patch.object(main, "ClusterAIService", return_value=service):
            with self.assertRaisesRegex(RuntimeError, "runtime failed"):
                async with main.lifespan(main.app):
                    self.fail("Failed startup must not enter the application lifespan")
        service.stop.assert_awaited_once_with()


if __name__ == "__main__":
    unittest.main()
