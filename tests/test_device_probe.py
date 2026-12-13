import subprocess
import sys
from types import SimpleNamespace

import pytest

import jp2zh_gui.device_probe as device_probe
from vram_profiles import MIB


@pytest.mark.parametrize("sm,uuid,expected", [
    (61, "abc", None), (75, "abc", 2777), (89, "GPU-def", 3100), (120, "unknown", 3100),
])
def test_probe_uses_build_floor_and_same_card_free_memory(monkeypatch, sm, uuid, expected):
    device = SimpleNamespace(name="GPU", major=sm // 10, minor=sm % 10, total_memory=4096 * MIB, uuid=uuid)
    cuda = SimpleNamespace(
        is_available=lambda: True, get_device_properties=lambda index: device,
        get_arch_list=lambda: ["sm_120", "sm_75", "sm_86"],
        mem_get_info=lambda index: (3100 * MIB, 4096 * MIB),
    )
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=cuda))
    monkeypatch.setattr(device_probe, "_windows_free_memory", lambda: {"def": 3300 * MIB, "abc": 2777 * MIB})
    data = device_probe.probe_cuda_memory()
    if expected is None:
        assert not data["torch_cuda"] and (data["unsupported_sm"], data["minimum_sm"]) == (61, 75)
    else:
        assert data["torch_cuda"] and data["gpu_free_bytes"] == expected * MIB


def test_probe_reads_selected_cuda_device(monkeypatch):
    device = SimpleNamespace(name="GPU 1", major=8, minor=6, total_memory=8192 * MIB, uuid="b")
    cuda = SimpleNamespace(
        is_available=lambda: True, get_device_properties={1: device}.__getitem__,
        get_arch_list=lambda: ["sm_75"], mem_get_info={1: (7000 * MIB, device.total_memory)}.__getitem__,
    )
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=cuda))
    monkeypatch.setattr(device_probe, "_windows_free_memory", lambda: {"a": 1000 * MIB, "b": 6900 * MIB})
    data = device_probe.probe_cuda_memory(1)
    assert data["gpu_name"] == "GPU 1" and data["gpu_free_bytes"] == 6900 * MIB


def test_windows_driver_probe_ignores_missing_or_invalid_rows(monkeypatch):
    monkeypatch.setattr(device_probe, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: SimpleNamespace(
        stdout=b"GPU-ABC, 3200\r\nGPU-other, [N/A]\r\nGPU-B, 0\r\n",
    ))
    assert device_probe._windows_free_memory() == {"abc": 3200 * MIB, "b": 0}

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("nvidia-smi", 3)

    monkeypatch.setattr(subprocess, "run", timeout)
    assert device_probe._windows_free_memory() == {}


def test_probe_marks_missing_whisperseg_model_as_unverified(tmp_path):
    onnx_cuda, status, detail = device_probe.probe_onnx_device(tmp_path / "missing.onnx")

    assert onnx_cuda is False
    assert status == "missing_model"
    assert "WhisperSeg model missing:" in detail


def test_direct_memory_probe_does_not_require_pythonpath(tmp_path, monkeypatch):
    import json

    monkeypatch.delenv("PYTHONPATH", raising=False)
    result = subprocess.run(
        [sys.executable, "-S", device_probe.__file__, "--memory-only"],
        cwd=tmp_path, capture_output=True, text=True, check=True, timeout=30,
    )
    assert "torch_cuda" in json.loads(result.stdout.splitlines()[-1])
