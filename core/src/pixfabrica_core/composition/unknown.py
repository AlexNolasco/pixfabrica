"""Placeholder clips for unknown or unregistered clip types.

These are returned by the registry deserializers when a clip_type is not
found. They preserve the original payload so jobs round-trip losslessly,
and are no-ops at render time.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from pixfabrica_core.clips.base import Clip, ClipCategory, PrepareContext
from pixfabrica_core.composition.config import ProjectSetting
from pixfabrica_core.composition.effect_def import EffectContext, EffectInstance

if TYPE_CHECKING:
    from pixfabrica_core.composition.job import RenderJob


class UnknownClip(Clip):
    """Placeholder for visual clips whose clip_type is not in the registry."""

    clip_type: ClassVar[str] = "__unknown__"
    clip_category: ClassVar[ClipCategory] = ClipCategory.UTILITY

    raw_clip_type: str = ""
    raw_data: dict[str, Any] = {}

    async def prepare(self, _ctx: PrepareContext, _bounds: Any = None) -> None:
        pass


class UnknownEffect(EffectInstance):
    """Placeholder for effect plugins whose effect_type is not in the registry."""

    effect_type: ClassVar[str] = "__unknown_effect__"

    raw_effect_type: str = ""
    raw_data: dict[str, Any] = {}

    async def prepare(self, _ctx: PrepareContext, _bounds: Any = None) -> None:
        pass

    def apply(self, _ctx: EffectContext) -> None:
        pass


class UnknownProjectSetting(ProjectSetting):
    """Placeholder for project settings whose setting_type is not in the registry."""

    setting_type: ClassVar[str] = "__unknown_config__"

    raw_setting_type: str = ""
    raw_data: dict[str, Any] = {}


@dataclass(frozen=True, slots=True)
class UnknownPluginRef:
    """Reference to an unregistered clip, effect, or project setting inside a RenderJob."""

    kind: Literal["clip", "effect", "setting"]
    type_id: str


def find_unknown_plugins(job: RenderJob) -> list[UnknownPluginRef]:
    """Return every unregistered clip, effect, or project setting in *job*."""
    from pixfabrica_core.clips.visual import VisualClip

    unknown: list[UnknownPluginRef] = []
    if isinstance(job.theme, UnknownProjectSetting):
        unknown.append(UnknownPluginRef("setting", job.theme.raw_setting_type))
    if isinstance(job.typography_setting, UnknownProjectSetting):
        unknown.append(UnknownPluginRef("setting", job.typography_setting.raw_setting_type))
    for track in job.tracks:
        for fx in track.effects:
            if isinstance(fx, UnknownEffect):
                unknown.append(UnknownPluginRef("effect", fx.raw_effect_type))
        for clip in track.clips:
            if isinstance(clip, UnknownClip):
                unknown.append(UnknownPluginRef("clip", clip.raw_clip_type))
                continue
            if isinstance(clip, VisualClip):
                for fx in clip.effects:
                    if isinstance(fx, UnknownEffect):
                        unknown.append(UnknownPluginRef("effect", fx.raw_effect_type))
    return unknown


def format_unknown_plugins_error(unknowns: list[UnknownPluginRef]) -> str:
    """Format unknown plugin references into a deterministic human-readable message."""
    clips = sorted({ref.type_id or "<missing clip_type>" for ref in unknowns if ref.kind == "clip"})
    effects = sorted(
        {ref.type_id or "<missing effect_type>" for ref in unknowns if ref.kind == "effect"}
    )
    settings = sorted(
        {ref.type_id or "<missing setting_type>" for ref in unknowns if ref.kind == "setting"}
    )
    parts: list[str] = []
    if clips:
        parts.append(f"unknown clip type(s): {', '.join(clips)}")
    if effects:
        parts.append(f"unknown effect type(s): {', '.join(effects)}")
    if settings:
        parts.append(f"unknown project setting(s): {', '.join(settings)}")
    return "; ".join(parts)
