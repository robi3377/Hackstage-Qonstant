"""Moment Scan record: the validated result of analyzing one clip.

Two layers:
- `MomentScanAnalysis` is what the analyzer fills in: Claude (through structured
  outputs, with this model's JSON schema) or the offline mock heuristic. Both are
  validated with the same Pydantic model.
- `MomentScanRecord` is what is stored and served: the analysis plus what the
  code knows for sure (the likely song from filming time vs the setlist, the
  frame timestamps, the per-second signals measured locally) and `_meta`.

Timestamps are seconds from the start of the clip. Small slips by the analyzer
(an energy of 1.02, a summary a few characters too long) are clamped or trimmed
instead of failing the whole record; wrong types or missing fields still fail.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator

from . import config

SCHEMA_VERSION = 1

SponsorName = Literal[tuple(s["name"] for s in config.SPONSORS)]  # type: ignore[valid-type]
Position = Literal[
    "top-left", "top-center", "top-right",
    "middle-left", "center", "middle-right",
    "bottom-left", "bottom-center", "bottom-right",
]
POSITIONS: tuple[str, ...] = Position.__args__   # type: ignore[attr-defined]
MomentKind = Literal["peak", "build_up", "drop", "calm", "crowd_reaction", "stage_moment", "sponsor_visible"]
ScanMode = Literal["claude", "mock", "mock_fallback"]
SongConfidence = Literal["high", "medium", "low", "simulated", "none"]

SCAN_LABELS = {"claude": "AI analysis", "mock": "Simulated analysis", "mock_fallback": "Simulated analysis"}


def _clamp(lo: float, hi: float):
    def clamp(value: Any) -> Any:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return min(max(float(value), lo), hi)
        return value
    return clamp


def _trim(limit: int):
    def trim(value: Any) -> Any:
        if isinstance(value, str):
            value = " ".join(value.split())
            return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"
        return value
    return trim


# ---------------------------------------------------------------------------
# What the analyzer fills in (Claude or the mock)
# ---------------------------------------------------------------------------
class TimeRange(BaseModel):
    start_s: float = Field(ge=0, description="Seconds from the clip start.")
    end_s: float = Field(ge=0, description="Seconds from the clip start, not before start_s.")

    clamp_times = field_validator("start_s", "end_s", mode="before")(_clamp(0.0, 1e9))

    @model_validator(mode="after")
    def _ordered(self) -> "TimeRange":
        if self.end_s < self.start_s:
            self.start_s, self.end_s = self.end_s, self.start_s
        return self


class KeyMoment(BaseModel):
    t_s: float = Field(ge=0, description="When it happens: seconds from the clip start.")
    kind: MomentKind
    label: str = Field(max_length=60, description="A few words, e.g. 'Chorus lights burst'. Never about a person's identity.")
    energy: float = Field(ge=0, le=1, description="Intensity of this moment, 0 = calm, 1 = the most intense.")

    clamp_time = field_validator("t_s", mode="before")(_clamp(0.0, 1e9))
    clamp_energy = field_validator("energy", mode="before")(_clamp(0.0, 1.0))
    trim_label = field_validator("label", mode="before")(_trim(60))


class SponsorSighting(BaseModel):
    sponsor: SponsorName = Field(description="Only sponsors from the given list.")
    area_pct: float = Field(ge=0, le=100, description="Approximate share of the frame the logo or banner covers, in percent.")
    position: Position = Field(description="Where in the frame, on a 3x3 grid.")
    time_ranges: list[TimeRange] = Field(min_length=1, description="When it is visible, in clip seconds.")

    clamp_area = field_validator("area_pct", mode="before")(_clamp(0.0, 100.0))

    @computed_field   # served in the record, not asked from the analyzer
    @property
    def size(self) -> Literal["small", "medium", "large"]:
        return "small" if self.area_pct < 2 else "medium" if self.area_pct < 8 else "large"


class Faces(BaseModel):
    foreground_faces: bool = Field(
        description="True if the face of somebody in the audience (not a performer) is clearly visible in the foreground. "
                    "Detection only: never identify anyone.")


class Quality(BaseModel):
    stability: float = Field(ge=0, le=1, description="1 = steady camera, 0 = very shaky.")
    sharpness: float = Field(ge=0, le=1, description="1 = sharp and in focus, 0 = blurry or noisy.")
    sound: float = Field(ge=0, le=1, description="1 = clear sound at a good level, 0 = silent or distorted.")
    overall: float = Field(ge=0, le=1, description="Overall technical quality.")
    notes: str = Field(max_length=160, description="One short sentence on the main quality issue or strength.")

    clamp_scores = field_validator("stability", "sharpness", "sound", "overall", mode="before")(_clamp(0.0, 1.0))
    trim_notes = field_validator("notes", mode="before")(_trim(160))


class CutSuggestion(BaseModel):
    start_s: float = Field(ge=0, description="Seconds from the clip start.")
    end_s: float = Field(ge=0, description="Seconds from the clip start, after start_s.")
    reason: str = Field(max_length=120, description="Why this part works best in an edit.")

    clamp_times = field_validator("start_s", "end_s", mode="before")(_clamp(0.0, 1e9))
    trim_reason = field_validator("reason", mode="before")(_trim(120))


class MomentScanAnalysis(BaseModel):
    """What Claude (structured outputs) or the mock heuristic returns for one clip."""

    key_moments: list[KeyMoment] = Field(min_length=1, max_length=8,
                                         description="1 to 8 moments, in time order.")
    sponsors: list[SponsorSighting] = Field(description="Listed sponsors that are visible. Empty if none.")
    faces: Faces
    quality: Quality
    cut_suggestion: CutSuggestion
    summary: str = Field(max_length=200, description="One or two neutral sentences. No identities.")

    trim_summary = field_validator("summary", mode="before")(_trim(200))

    @field_validator("key_moments", mode="before")
    @classmethod
    def _at_most_eight(cls, value: Any) -> Any:
        return value[:8] if isinstance(value, list) else value

    def fit_to_clip(self, duration_s: float) -> "MomentScanAnalysis":
        """Clamp every timestamp to the clip, sort moments, merge duplicate sponsors."""
        d = max(0.0, float(duration_s))
        fit = lambda t: round(min(max(t, 0.0), d), 2)   # noqa: E731
        moments = sorted((m.model_copy(update={"t_s": fit(m.t_s)}) for m in self.key_moments), key=lambda m: m.t_s)
        merged: dict[str, SponsorSighting] = {}
        for s in self.sponsors:
            ranges = [TimeRange(start_s=fit(r.start_s), end_s=fit(r.end_s)) for r in s.time_ranges]
            if s.sponsor in merged:
                prev = merged[s.sponsor]
                merged[s.sponsor] = prev.model_copy(update={
                    "time_ranges": prev.time_ranges + ranges, "area_pct": max(prev.area_pct, s.area_pct)})
            else:
                merged[s.sponsor] = s.model_copy(update={"time_ranges": ranges})
        start, end = sorted((fit(self.cut_suggestion.start_s), fit(self.cut_suggestion.end_s)))
        if end - start < min(1.0, d):
            start, end = 0.0, round(d, 2)
        cut = self.cut_suggestion.model_copy(update={"start_s": start, "end_s": end})
        return self.model_copy(update={"key_moments": moments, "sponsors": list(merged.values()), "cut_suggestion": cut})


# ---------------------------------------------------------------------------
# What the code adds, and the stored record
# ---------------------------------------------------------------------------
class LikelySong(BaseModel):
    title: str | None = Field(description="Setlist song playing at the clip's midpoint, or None outside the setlist.")
    source: Literal["filming_time_vs_setlist"] = "filming_time_vs_setlist"
    confidence: SongConfidence = Field(description="From how the filming time is known: the video's own time = high, "
                                                   "the phone's file time = medium, the upload time = low.")
    filmed_at_source: str | None
    clip_start_show_s: float | None = Field(description="Where the clip starts, in seconds from the show start.")
    songs_in_clip: list[str] = Field(default_factory=list, description="Every setlist song the clip overlaps.")
    in_label_catalog: bool


class FrameInfo(BaseModel):
    index: int
    t_s: float


class Signals(BaseModel):
    """Per-second numbers measured locally with ffmpeg + NumPy (index = second of the clip)."""

    seconds: int
    loudness_db: list[float] = Field(description="RMS level of the audio, dBFS (-100 = silence).")
    loudness: list[float] = Field(description="Loudness mapped to 0-1 (-60 dBFS = 0, -6 dBFS = 1).")
    motion: list[float] = Field(description="Mean absolute difference between consecutive frames, 0-1.")
    shake: list[float] = Field(description="Camera movement: share of the frame the image shifts per second.")
    sharpness: list[float] = Field(description="Variance of the Laplacian (higher = sharper).")
    energy: list[float] = Field(description="0.6 x loudness + 0.4 x normalized motion, 0-1.")
    clipping: list[float] = Field(description="Share of audio samples at full scale (distortion).")
    has_audio: bool


class ScanMeta(BaseModel):
    mode: ScanMode
    model: str | None = Field(description="Claude model that answered, or None for the mock.")
    ai_generated: Literal[True] = True
    simulated: bool = Field(description="True when the mock heuristic produced the analysis.")
    label: str = Field(description="'AI analysis' or 'Simulated analysis', as shown to the fan.")
    ai_label: str = config.AI_LABEL
    analysis_ms: int = Field(description="How long the analysis took (frames, signals and model call).")
    frames_analyzed: int
    cached: bool = Field(description="True when the analysis came from the cache (same file content).")
    attempts: int = Field(description="Claude attempts made (0 in mock mode).")
    input_tokens: int | None = Field(default=None, description="Input tokens Claude billed over all attempts that got an "
                                                               "answer (None in mock mode and in records from before stage 9).")
    output_tokens: int | None = Field(default=None, description="Output tokens Claude billed over those attempts.")
    fallback_reason: str | None = None
    virtual: bool = Field(default=False, description="True for seeded simulated clips that have no video: "
                                                     "their signals are generated, not measured.")
    schema_version: int = SCHEMA_VERSION
    scanned_at: str


class MomentScanRecord(MomentScanAnalysis):
    """Stored in clips.scan_json and served by GET /api/clips/{id}. `_meta` describes how it was made."""

    model_config = ConfigDict(populate_by_name=True)

    likely_song: LikelySong
    frames: list[FrameInfo]
    signals: Signals
    duration_s: float
    meta: ScanMeta = Field(alias="_meta")

    def to_json(self) -> str:
        return self.model_dump_json(by_alias=True)
