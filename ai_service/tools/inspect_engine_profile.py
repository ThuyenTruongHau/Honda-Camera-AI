"""Print TensorRT input profiles without running inference or changing the engine."""
import argparse
import hashlib
import json
from pathlib import Path
import sys


def read_header(path):
    """Ultralytics exports may prefix the TensorRT plan with length + JSON."""
    with path.open("rb") as source:
        size = int.from_bytes(source.read(4), "little")
        if 0 < size <= min(1024 * 1024, path.stat().st_size - 4):
            try:
                metadata = json.loads(source.read(size).decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                pass
            else:
                if isinstance(metadata, dict):
                    return 4 + size, metadata
    return 0, {}


def print_profiles(engine, trt):
    print("Optimization profiles:", engine.num_optimization_profiles)
    if hasattr(engine, "num_io_tensors"):
        inputs = [
            (engine.get_tensor_name(i), None)
            for i in range(engine.num_io_tensors)
            if engine.get_tensor_mode(engine.get_tensor_name(i)) == trt.TensorIOMode.INPUT
        ]
    else:
        per_profile = engine.num_bindings // max(1, engine.num_optimization_profiles)
        inputs = [
            (engine.get_binding_name(i), i)
            for i in range(per_profile) if engine.binding_is_input(i)
        ]
    for name, binding in inputs:
        shape = tuple(engine.get_tensor_shape(name) if binding is None
                      else engine.get_binding_shape(binding))
        dtype = (engine.get_tensor_dtype(name) if binding is None
                 else engine.get_binding_dtype(binding))
        print(f"\nInput: {name}  dtype={dtype}  declared_shape={shape}")
        for profile in range(engine.num_optimization_profiles):
            if all(d > 0 for d in shape):
                bounds = [shape, shape, shape]
            elif binding is None:
                bounds = engine.get_tensor_profile_shape(name, profile)
            else:
                bounds = engine.get_profile_shape(profile, binding)
            minimum, optimum, maximum = [tuple(dims) for dims in bounds]
            print(f"  Profile {profile}: MIN={minimum} OPT={optimum} MAX={maximum}")
            if len(shape) == 4:
                target = (3, 480, 640)
                fits_image = all(lo <= value <= hi for lo, value, hi in
                                 zip(minimum[1:], target, maximum[1:]))
                print("    NCHW batch range:", f"{minimum[0]}..{maximum[0]}",
                      "| C=3,H=480,W=640 within bounds:", fits_image)
    print("\nBounds describe this engine; the running backend must also select a matching profile.")


def main():
    # Show progress immediately, including when output is redirected to a file.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(line_buffering=True)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engine", type=Path, help="Exact .engine file used by AI")
    parser.add_argument("--metadata-only", action="store_true",
                        help="Read export metadata only; does not require CUDA/TensorRT")
    parser.add_argument("--device", type=int, default=0, help="CUDA device index (default: 0)")
    args = parser.parse_args()
    print("[1/6] Starting engine inspection")
    print("Python:", sys.executable)
    path = args.engine.expanduser().resolve(strict=True)
    print("Engine:", path)
    print("[2/6] Reading engine metadata and SHA256")
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    offset, metadata = read_header(path)
    print("SHA256:", digest.hexdigest())
    print("Embedded metadata:", json.dumps({k: metadata[k] for k in
          ("version", "batch", "imgsz", "channels", "args") if k in metadata}))
    if args.metadata_only:
        print("Metadata is NOT the actual TensorRT profile; rerun without --metadata-only on the AI GPU host.")
        return
    try:
        print("[3/6] Importing PyTorch")
        import torch
        print("[4/6] Importing TensorRT")
        import tensorrt as trt
    except ImportError as exc:
        raise RuntimeError(f"Run using the AI Python environment with PyTorch and TensorRT installed. {exc}") from exc
    print("[5/6] Checking CUDA and loading engine")
    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is unavailable. Run this on the AI GPU host using its Python environment.")
    logger = trt.Logger(trt.Logger.WARNING)
    with torch.cuda.device(args.device):
        torch.cuda.init()
        trt.init_libnvinfer_plugins(logger, "")
        print("TensorRT:", trt.__version__)
        print("GPU:", torch.cuda.get_device_name(args.device))
        runtime = trt.Runtime(logger)
        if metadata.get("dla") is not None:
            runtime.DLA_core = int(metadata["dla"])
        print("Deserializing TensorRT engine...")
        with path.open("rb") as source:
            source.seek(offset)
            engine = runtime.deserialize_cuda_engine(source.read())
        if engine is None:
            raise RuntimeError("Cannot deserialize engine; inspect TensorRT messages and runtime/GPU compatibility.")
        try:
            print("[6/6] Reading input profiles")
            print_profiles(engine, trt)
        finally:
            del engine


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)
