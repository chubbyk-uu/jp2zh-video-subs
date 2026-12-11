"""GPU memory profiles shared by the GUI and pipeline."""
from __future__ import annotations

from dataclasses import dataclass


MIB = 1024**2
DEFAULT_VRAM_PROFILE = 12


@dataclass(frozen=True)
class VramProfile:
    asr_batch_size: int = 24
    translation_gpu_layers: int | None = None
    translation_ubatch: int | None = None
    minimum_free_mib: int = 7168


VRAM_PROFILES = {
    12: VramProfile(),
    10: VramProfile(),
    # Windows long-video translation used ~6460 MiB above idle at 8 GiB and
    # ~4250 MiB with 18 layers. Keep the admission thresholds above both.
    8: VramProfile(translation_ubatch=128),
    6: VramProfile(asr_batch_size=8, translation_gpu_layers=18, minimum_free_mib=5120),
}


def profile_supports_models(profile: int, asr: str, translator: str | None) -> bool:
    return profile == DEFAULT_VRAM_PROFILE or (asr == "anime" and translator in (None, "galtransl"))


def profile_fits_capacity(profile: int, total_bytes: int) -> bool:
    # Drivers may reserve a portion of a nominal 6/8/10/12 GiB card.
    return total_bytes >= (profile * 1024 - 256) * MIB


def minimum_free_mib(profile: int, asr: str, translator: str | None) -> int:
    return max(
        asr_free_mib(asr),
        translation_free_mib(profile, translator) if translator is not None else 0,
    )


def asr_free_mib(asr: str) -> int:
    return 4096 if asr == "anime" else 11264


def translation_free_mib(profile: int, translator: str) -> int:
    return {"sakura": 10240, "sugoi": 11264}.get(translator, VRAM_PROFILES[profile].minimum_free_mib)
