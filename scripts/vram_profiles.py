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
    anime_free_mib: int = 4096
    anime_dtype: str | None = None
    anime_reload_free_mib: int | None = None


VRAM_PROFILES = {
    12: VramProfile(),
    10: VramProfile(),
    # Windows long-video translation used ~6460 MiB above idle at 8 GiB and
    # ~4250 MiB with 18 layers. Keep the admission thresholds above both.
    8: VramProfile(translation_ubatch=128),
    6: VramProfile(asr_batch_size=8, translation_gpu_layers=18, minimum_free_mib=5120),
    # Windows dialogue runs added ~2.3 GiB for ASR and ~1.8 GiB for translation.
    # Use FP16 for the aligner across the tier, including sm_75 devices.
    4: VramProfile(asr_batch_size=4, translation_gpu_layers=6, translation_ubatch=128,
                   minimum_free_mib=2560, anime_free_mib=3072, anime_dtype="float16",
                   anime_reload_free_mib=2560),
}


def profile_supports_models(profile: int, asr: str, translator: str | None) -> bool:
    return profile == DEFAULT_VRAM_PROFILE or (asr == "anime" and translator in (None, "galtransl"))


def profile_fits_capacity(profile: int, total_bytes: int) -> bool:
    # Drivers may reserve a portion of a card's nominal capacity.
    return total_bytes >= (profile * 1024 - 256) * MIB


def minimum_free_mib(profile: int, asr: str, translator: str | None) -> int:
    return max(
        asr_free_mib(profile, asr),
        translation_free_mib(profile, translator) if translator is not None else 0,
    )


def asr_free_mib(profile: int, asr: str, *, reload_model: bool = False) -> int:
    if asr != "anime":
        return 11264
    settings = VRAM_PROFILES[profile]
    # After the initial admission check, the shared process retains its CUDA
    # context. Loading the next model added ~2 GiB after releasing the last.
    if reload_model and settings.anime_reload_free_mib is not None:
        return settings.anime_reload_free_mib
    return settings.anime_free_mib


def translation_free_mib(profile: int, translator: str) -> int:
    return {"sakura": 10240, "sugoi": 11264}.get(translator, VRAM_PROFILES[profile].minimum_free_mib)
