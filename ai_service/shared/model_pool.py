"""Demand-loaded models owned by one inference process."""
import gc
import logging
import sys
import time

from shared.model_runtime import ModelConfigurationError


logger = logging.getLogger("camera_ai_service")


def release_unused_memory():
    gc.collect()
    torch = sys.modules.get("torch")
    try:
        if torch is not None and torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        logger.warning("MODEL_CACHE_RELEASE_FAILED")


class ModelPool:
    def __init__(self, definitions, health, loader, idle_seconds=60, retry_seconds=10, clock=time.monotonic):
        self.definitions, self.health, self.loader = definitions, health, loader
        self.idle_seconds, self.retry_seconds, self.clock = idle_seconds, retry_seconds, clock
        self.loaded, self.failures, self.last_needed = {}, {}, {}
        self.states = {mid: "inactive" for mid in definitions}
        self.loading = None
        self.last_report = None

    def publish(self, counts):
        states = {}
        for mid in sorted(set(self.definitions) | set(counts) | set(self.failures)):
            state = "loading" if mid == self.loading else (
                "ready" if mid in self.loaded else "failed" if mid in self.failures
                else self.states.get(mid, "inactive"))
            states[mid] = {"state": state, "camera_count": counts.get(mid, 0),
                           "batch_size": self.definitions.get(mid, {}).get("batch_size")}
            if mid in self.failures:
                states[mid].update({k: v for k, v in self.failures[mid].items() if k != "retry_at"})
        failures = [self.failures[mid] for mid in sorted(counts) if mid in self.failures]
        report = {"models": states, "ready": all(mid in self.loaded for mid in counts),
                  "error": bool(failures),
                  "error_type": failures[0]["error_type"] if failures else "",
                  "error_message": failures[0]["error_message"] if failures else ""}
        if report != self.last_report:
            self.health.update(report)
            self.last_report = report

    def unload(self, mid):
        if mid in self.loaded:
            del self.loaded[mid]
            release_unused_memory()
            self.states[mid] = "unloaded"
            logger.info("MODEL_UNLOADED model_id=%s", mid)

    def fail(self, mid, exc):
        self.unload(mid)
        self.failures[mid] = {"error_type": type(exc).__name__, "error_message": str(exc),
                              "retry_at": self.clock() + self.retry_seconds}
        logger.error("MODEL_FAILED model_id=%s error_type=%s reason=%s", mid, type(exc).__name__, exc)

    def sync(self, counts):
        now = self.clock()
        for mid in counts:
            self.last_needed[mid] = now
        for mid in list(self.loaded):
            if mid not in counts and now - self.last_needed[mid] >= self.idle_seconds:
                self.unload(mid)
        for mid in list(self.failures):
            if mid not in counts:
                self.failures.pop(mid)
                if mid not in self.definitions:
                    self.last_needed.pop(mid, None)
        # At most one loading attempt per pass; a failed model cannot starve
        # inference on the models that are already available.
        for mid in sorted(counts):
            if mid in self.loaded or now < self.failures.get(mid, {}).get("retry_at", 0):
                continue
            self.failures.pop(mid, None)
            self.loading = mid
            self.health.update(loading_since=self.clock(), loading_model_id=mid)
            self.publish(counts)
            try:
                if mid not in self.definitions:
                    raise ModelConfigurationError(f"Unknown model_id={mid}; check MODELS_CONFIG_PATH")
                logger.info("MODEL_REQUIRED model_id=%s cameras=%s", mid, counts[mid])
                self.loaded[mid] = self.loader(self.definitions[mid]["weight_path"])
            except Exception as exc:
                self.fail(mid, exc)
            finally:
                self.loading = None
                self.health.update(loading_since=0.0, loading_model_id="")
            break
        self.publish(counts)

    def close(self):
        for mid in list(self.loaded):
            self.unload(mid)
