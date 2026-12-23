"""Multiple camera groups share an inference process without mixing models."""
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from services.cluster_detector import detector_process, publish_result, select_batch


def prediction(occupied=False):
    boxes = [[0, 0, 10, 10, .9, 0]] if occupied else []
    return SimpleNamespace(names={0: "shelf"}, boxes=SimpleNamespace(
        data=np.array(boxes, dtype=float).reshape(-1, 6)))


class MultiModelInferenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # A cold Windows import can outlive the simulated 3 s frame lifetime.
        import torch
        import ultralytics

    def setUp(self):
        self.stop = threading.Event()
        timeout = threading.Timer(10, self.stop.set)
        timeout.start()
        self.addCleanup(timeout.cancel)
        self.authority, self.frames, self.results, self.health = {}, {}, {}, {}
        self.config = {"cluster_max_frame_age": 3, "cluster_inference_batch_size": 4,
                       "model_retry_seconds": 10, "models": {
                           "a": {"weight_path": "a.engine", "batch_size": 4},
                           "b": {"weight_path": "b.engine", "batch_size": 2},
                           "z": {"weight_path": "bad.engine", "batch_size": 4}}}

    def add(self, cid, mid, tag):
        self.authority[cid] = {"epoch": 2, "deadline": time.monotonic() + 30, "model_id": mid}
        self.frames[(cid, 2)] = {"camera_id": cid, "assignment_epoch": 2, "model_id": mid,
            "captured_at": time.time(), "group_id": "BUSINESS",
            "roi": [{"name": str(tag + 100), "x1": 0, "y1": 0, "x2": 10, "y2": 10}],
            "frame": np.full((10, 10, 3), tag, dtype=np.uint8)}

    def run_detector(self, loader):
        with patch("services.cluster_detector.load_detection_model", side_effect=loader), \
                patch("services.cluster_detector.setup_logger", return_value=Mock()), \
                patch("services.cluster_detector.DetectionEvidence"), \
                patch("shared.model_pool.release_unused_memory"):
            detector_process(self.authority, self.frames, self.results, self.health, self.stop, self.config)

    def test_batches_respect_model_and_limit_while_bad_model_does_not_block_others(self):
        for i in range(6):
            self.add(f"a{i}", "a", i)
        for i in range(3):
            self.add(f"b{i}", "b", i + 10)
        self.add("bad", "z", 99)
        seen, calls = set(), []

        def predict(mid, frames, **options):
            tags = [int(frame[0, 0, 0]) for frame in frames]
            self.assertLessEqual(len(frames), self.config["models"][mid]["batch_size"])
            self.assertTrue(all(tag < 10 if mid == "a" else 10 <= tag < 20 for tag in tags))
            self.assertFalse(seen.intersection(tags), "A source frame was processed twice")
            seen.update(tags)
            calls.append(mid)
            if len(seen) == 9:
                self.stop.set()
            return [prediction(mid == "a") for _ in frames]

        models = {mid: Mock() for mid in ("a", "b")}
        for mid, model in models.items():
            model.predict.side_effect = lambda frames, mid=mid, **options: predict(mid, frames, **options)

        def load(path):
            if path == "bad.engine":
                raise RuntimeError("bad model")
            return models[path[0]], 0

        self.run_detector(load)
        self.assertEqual(len(self.results), 9)
        self.assertNotIn(("bad", 2), self.results)
        self.assertIn("b", calls)
        for (cid, epoch), result in self.results.items():
            expected = "hang" if cid.startswith("a") else "trong"
            self.assertTrue(all(point == {"label": expected, "group_id": "BUSINESS"}
                                for point in result["points"].values()))
        self.assertEqual(self.health["models"]["z"]["state"], "failed")

    def test_inference_exception_is_local_to_its_model(self):
        self.add("a", "a", 1)
        self.add("b", "b", 11)
        bad, good = Mock(), Mock()
        bad.predict.side_effect = RuntimeError("inference failed")
        def predict(*args, **kwargs):
            self.stop.set()
            return [prediction()]
        good.predict.side_effect = predict
        self.run_detector(lambda path: (bad if path == "a.engine" else good, 0))
        self.assertEqual(set(self.results), {("b", 2)})
        self.assertTrue(self.health["error"])

    def test_batch_fairness_switches_to_camera_that_has_waited_longer(self):
        self.add("a", "a", 1)
        self.add("b", "b", 11)
        batch = select_batch(self.frames, self.authority, {}, {("a", 2): 2}, self.config)
        self.assertEqual(batch[0]["model_id"], "b")

    def test_old_model_frame_cannot_be_selected_or_published(self):
        self.add("a", "a", 1)
        self.authority["a"]["model_id"] = "b"
        self.assertEqual(select_batch(self.frames, self.authority, {}, {}, self.config), [])
        item = self.frames[("a", 2)]
        self.assertFalse(publish_result(item, {"101": "hang"}, self.authority, self.results))

    def test_lease_lost_during_loading_cannot_publish(self):
        self.add("a", "a", 1)
        model = Mock()
        def load(path):
            self.authority.clear()
            self.stop.set()
            return model, 0
        self.run_detector(load)
        model.predict.assert_not_called()
        self.assertEqual(self.results, {})


if __name__ == "__main__":
    unittest.main()
