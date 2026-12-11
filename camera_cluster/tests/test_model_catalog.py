"""Group-to-model routing is catalog configuration, independent of ownership."""
import json
import tempfile
import unittest
from pathlib import Path

from core.camera_catalog import load_camera_catalog


class ModelCatalogTests(unittest.TestCase):
    def camera(self, cid="cam1", **values):
        return {"camera_id": cid, "camera_path": "rtsp://user:secret@offline.test/stream",
                "group_id": "BUSINESS", "roi": [{"name": cid, "x1": 0, "y1": 0, "x2": 10, "y2": 10}],
                **values}

    def load(self, data):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cameras.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            return load_camera_catalog(path)

    def catalog(self, cameras=None, groups=None):
        return {"schema_version": 2, "inference_groups": groups or {
            "HN": {"model_id": "hn_v1"}, "HN_OTHER": {"model_id": "hn_v1"},
            "HNAE": {"model_id": "hnae_v1"}},
            "cameras": cameras if cameras is not None else [self.camera(inference_group_id="HN")]}

    def test_legacy_array_and_v1_use_default_without_repurposing_business_group(self):
        for data in ([self.camera()], {"schema_version": 1, "cameras": [self.camera()]}):
            result = self.load(data)[0]
            self.assertEqual(result["model_id"], "default")
            self.assertEqual(result["group_id"], "BUSINESS")

    def test_v2_resolves_models_and_allows_groups_to_share_one_model(self):
        cameras = [self.camera(f"cam{i}", inference_group_id=group)
                   for i, group in enumerate(("HN", "HN_OTHER", "HNAE"))]
        result = self.load(self.catalog(cameras))
        self.assertEqual([row["model_id"] for row in result], ["hn_v1", "hn_v1", "hnae_v1"])
        self.assertTrue(all(row["group_id"] == "BUSINESS" for row in result))

    def test_unknown_or_missing_group_is_rejected(self):
        for group in ("missing", ""):
            with self.subTest(group=group), self.assertRaises(ValueError):
                self.load(self.catalog([self.camera(inference_group_id=group)]))

    def test_six_distinct_models_are_rejected_but_six_groups_can_share_one(self):
        groups = {f"g{i}": {"model_id": f"m{i}"} for i in range(6)}
        with self.assertRaisesRegex(ValueError, "5 distinct models"):
            self.load(self.catalog([], groups))
        for group in groups.values():
            group["model_id"] = "shared"
        self.assertEqual(self.load(self.catalog([], groups)), [])

    def test_direct_camera_model_override_is_rejected_without_logging_credentials(self):
        with self.assertRaises(ValueError) as error:
            self.load(self.catalog([self.camera(inference_group_id="HN", model_id="wrong")]))
        self.assertNotIn("secret", str(error.exception))

    def test_groups_require_version_two(self):
        with self.assertRaises(ValueError):
            self.load([self.camera(inference_group_id="HN")])


if __name__ == "__main__":
    unittest.main()
