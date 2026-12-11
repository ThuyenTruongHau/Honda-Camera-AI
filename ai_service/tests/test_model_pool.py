"""Demand loading, idle release and model-specific failure recovery."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from core.model_catalog import load_model_catalog, validate_models
from shared.model_pool import ModelPool


class ModelCatalogTests(unittest.TestCase):
    def test_legacy_weight_path_is_a_single_default_model(self):
        self.assertEqual(load_model_catalog({"weight_path": "legacy.engine"}),
                         {"default": {"weight_path": "legacy.engine", "batch_size": 4}})

    def test_file_defines_per_model_batch_and_inherits_global_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "models.json"
            path.write_text(json.dumps({"models": {"a": {"weight_path": "a.engine"},
                "b": {"weight_path": "b.engine", "batch_size": 2}}}), encoding="utf-8")
            models = load_model_catalog({"models_config_path": str(path), "cluster_inference_batch_size": 4})
        self.assertEqual(models["a"]["batch_size"], 4)
        self.assertEqual(models["b"]["batch_size"], 2)

    def test_invalid_and_oversized_catalogs_are_rejected(self):
        for models in ({}, {str(i): {"weight_path": "a.engine"} for i in range(6)},
                       {"a": {"weight_path": "a", "batch_size": 0}},
                       {" a": {"weight_path": "a"}}, {"a": {"weight_path": " "}}):
            with self.subTest(models=models), self.assertRaises(ValueError):
                validate_models(models)


class ModelPoolTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.health = {}
        self.loader = Mock(side_effect=lambda path: (Mock(name=path), 0))
        self.pool = ModelPool(validate_models({"a": {"weight_path": "a.engine"},
                                               "b": {"weight_path": "b.engine"}}),
                              self.health, self.loader, idle_seconds=60, retry_seconds=10,
                              clock=lambda: self.now)
        context = patch("shared.model_pool.release_unused_memory")
        context.start()
        self.addCleanup(context.stop)
        self.addCleanup(self.pool.close)

    def test_only_assigned_models_load_once_even_with_no_frames(self):
        self.pool.sync({})
        self.loader.assert_not_called()
        self.pool.sync({"a": 50})
        self.pool.sync({"a": 50})
        self.loader.assert_called_once_with("a.engine")
        self.assertEqual(self.health["models"]["b"]["state"], "inactive")
        self.assertEqual(self.health["models"]["a"]["camera_count"], 50)
        self.assertTrue(self.health["ready"])

    def test_idle_model_unloads_after_grace_and_reloads_when_needed(self):
        self.pool.sync({"a": 1})
        self.now += 59
        self.pool.sync({})
        self.assertIn("a", self.pool.loaded)
        self.now += 1
        self.pool.sync({})
        self.assertNotIn("a", self.pool.loaded)
        self.assertEqual(self.health["models"]["a"]["state"], "unloaded")
        self.pool.sync({"a": 1})
        self.assertEqual(self.loader.call_count, 2)

    def test_new_camera_during_grace_reuses_model_and_resets_idle_timer(self):
        self.pool.sync({"a": 1})
        self.now += 59
        self.pool.sync({"a": 2})
        self.now += 2
        self.pool.sync({})
        self.assertIn("a", self.pool.loaded)
        self.loader.assert_called_once()

    def test_failed_model_retries_without_unloading_other_models(self):
        def load(path):
            if path == "a.engine":
                raise RuntimeError("bad engine")
            return Mock(), 0
        self.loader.side_effect = load
        self.pool.sync({"a": 1, "b": 1})
        self.pool.sync({"a": 1, "b": 1})
        self.assertIn("b", self.pool.loaded)
        self.assertNotIn("a", self.pool.loaded)
        self.assertEqual(self.loader.call_count, 2)
        self.pool.sync({"a": 1, "b": 1})
        self.assertEqual(self.loader.call_count, 2)
        self.now += 10
        self.loader.side_effect = lambda path: (Mock(), 0)
        self.pool.sync({"a": 1, "b": 1})
        self.assertTrue(self.health["ready"])
        self.assertFalse(self.health["error"])

    def test_unknown_model_does_not_fall_back_to_other_weights(self):
        self.pool.sync({"missing": 1})
        self.loader.assert_not_called()
        self.assertEqual(self.health["models"]["missing"]["state"], "failed")
        self.assertIn("Unknown model_id", self.health["error_message"])

    def test_loading_state_is_visible_during_warmup(self):
        def load(path):
            self.assertEqual(self.health["loading_model_id"], "a")
            self.assertEqual(self.health["models"]["a"]["state"], "loading")
            self.assertFalse(self.health["ready"])
            return Mock(), 0
        self.loader.side_effect = load
        self.pool.sync({"a": 1})
        self.assertEqual(self.health["loading_since"], 0)
        self.assertTrue(self.health["ready"])


if __name__ == "__main__":
    unittest.main()
