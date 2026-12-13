#!/usr/bin/env python3
"""Lightweight subprocess probe for the GUI's CUDA status panel."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

# The GUI and CLI both launch this file directly from arbitrary working directories.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from portable_runtime import prepare_llama_cuda_dependencies, prepare_onnx_cuda_dependencies, project_root
from vram_profiles import MIB


def _windows_free_memory() -> dict[str, int]:
    """Snapshot physical VRAM before this short-lived probe creates its CUDA context."""
    if sys.platform != "win32":
        return {}
    smi = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "nvidia-smi.exe"
    try:
        result = subprocess.run(
            [str(smi), "--query-gpu=uuid,memory.free", "--format=csv,noheader,nounits"],
            capture_output=True, timeout=3, check=True, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    available = {}
    for row in result.stdout.decode("ascii", errors="replace").splitlines():
        uuid, _, free = row.partition(",")
        if uuid.startswith("GPU-") and free.strip().isdigit():
            available[uuid[4:].lower()] = int(free) * MIB
    return available


def probe_onnx_device(model: Path) -> tuple[bool, str, str]:
    if not model.is_file():
        return False, "missing_model", f"WhisperSeg model missing: {model}"
    try:
        prepare_onnx_cuda_dependencies()
        import onnxruntime as ort

        providers = ort.get_available_providers()
        actual_providers: list[str] = []
        if "CUDAExecutionProvider" in providers:
            session = ort.InferenceSession(
                str(model),
                providers=["CUDAExecutionProvider", "CPUExecutionProvider"],
            )
            actual_providers = list(session.get_providers())
        onnx_cuda = bool(actual_providers and actual_providers[0] == "CUDAExecutionProvider")
        status = "cuda" if onnx_cuda else "cpu"
        detail = (
            f"ONNX Runtime providers: {', '.join(providers)}; "
            f"WhisperSeg session: {', '.join(actual_providers) if actual_providers else 'CUDA unavailable'}"
        )
        return onnx_cuda, status, detail
    except Exception as exc:  # pragma: no cover - depends on packaged runtime
        return False, "unavailable", f"ONNX Runtime: {type(exc).__name__}: {exc}"


def probe_cuda_memory(device_index: int = 0) -> dict[str, object]:
    from portable_runtime import prepare_windows_dll_search

    physical_free = _windows_free_memory()
    prepare_windows_dll_search()
    import torch

    if not torch.cuda.is_available():
        return {"torch_cuda": False}
    properties = torch.cuda.get_device_properties(device_index)
    # Check the build's lower bound, not exact membership (e.g. sm_89 can
    # run an sm_86 build). Skip GPU sessions on unsupported older cards.
    sm = properties.major * 10 + properties.minor
    minimum = min((int(match[1]) for arch in torch.cuda.get_arch_list()
                   if (match := re.fullmatch(r"(?:sm|compute)_(\d+)", arch))), default=None)
    if minimum is not None and sm < minimum:
        return {"torch_cuda": False, "gpu_name": properties.name,
                "gpu_total_bytes": properties.total_memory, "gpu_free_bytes": None,
                "unsupported_sm": sm, "minimum_sm": minimum}
    free, total = torch.cuda.mem_get_info(device_index)
    # On WDDM a fresh CUDA process can report the same budget even when
    # other processes use VRAM. Match by UUID, never by display order.
    uuid = str(getattr(properties, "uuid", "")).lower().removeprefix("gpu-")
    if uuid in physical_free:
        free = min(free, physical_free[uuid])
    return {"torch_cuda": True, "gpu_name": properties.name,
            "gpu_total_bytes": min(total, properties.total_memory), "gpu_free_bytes": free}


def probe_devices(*, memory_only: bool = False, device_index: int = 0) -> dict[str, object]:
    prepare_llama_cuda_dependencies()
    result: dict[str, object] = {
        "torch_cuda": False,
        "onnx_cuda": False,
        "onnx_status": "unavailable",
        "llama_cuda": False,
        "gpu_name": "",
        "gpu_total_bytes": None,
        "gpu_free_bytes": None,
        "unsupported_sm": None,
        "minimum_sm": None,
    }
    details: list[str] = []

    try:
        result.update(probe_cuda_memory(device_index))
        details.append(f"PyTorch CUDA: {result['torch_cuda']}")
    except Exception as exc:  # pragma: no cover - depends on packaged runtime
        details.append(f"PyTorch: {type(exc).__name__}: {exc}")

    if memory_only or result["unsupported_sm"]:
        result["details"] = "\n".join(details)
        return result

    onnx_cuda, onnx_status, onnx_detail = probe_onnx_device(
        project_root() / "models" / "whisperseg" / "model.onnx"
    )
    result["onnx_cuda"] = onnx_cuda
    result["onnx_status"] = onnx_status
    details.append(onnx_detail)

    try:
        from llama_cpp import llama_cpp

        supports_gpu = getattr(llama_cpp, "llama_supports_gpu_offload", None)
        result["llama_cuda"] = bool(supports_gpu and supports_gpu())
        details.append(f"llama.cpp GPU offload: {result['llama_cuda']}")
    except Exception as exc:  # pragma: no cover - depends on packaged runtime
        details.append(f"llama.cpp: {type(exc).__name__}: {exc}")

    result["details"] = "\n".join(details)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--memory-only", action="store_true")
    parser.add_argument("--device-index", type=int, default=0)
    print(json.dumps(probe_devices(**vars(parser.parse_args())), ensure_ascii=True))
