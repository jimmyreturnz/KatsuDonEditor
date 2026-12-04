"""Gimmick editor session state and the structures its tools write.

Three things live here, all of them free of Qt so they can be tested directly:

* the **pairing index** -- which difficulty a gimmick session edits, remembered
  permanently in `gimmick_index.json` beside the song library's `song_index.json`
* the **base timing snapshot** -- a copy of the document's timing taken when the
  session is created
* the **structure builders** -- the exact timing points and hit objects each
  gimmick tool emits

Why a base timing snapshot exists
---------------------------------
A gimmick fills the file with 60000 BPM lines. Every one of those restarts
measure counting and collapses the snap grid, so a chart view that derived its
grid from the document being edited would redraw itself under the user's cursor
on every placement. The snapshot is taken once, before any of that, and drives
snaps, wheel scroll and the BPM overlay for the life of the pairing. It is never
recomputed from the edited file.

The output file *is* expected to end up with shifted barline phase. Placements
deliberately write no phase-restoring lines: the snapshot keeps the editor
smooth, not the map.

SV is likewise not auto-restored. An uninherited point resets SV to 1.0x
(`osu_io.timing.sv_at`), so every structure here silently drops the green-line SV
in force at its time. Putting a green line back is the SV layers' job, and they
place it on the same millisecond as the red line by design. When they do,
**the green line must be ordered after the red one**: osu! resolves a shared
timestamp by file order, and `sorted_by_time` is a stable sort on time alone.
"""
from __future__ import annotations

import math

import json
from bisect import bisect_left
from dataclasses import dataclass
from pathlib import Path

from model.hit_object import (
    HITSOUND_CLAP,
    HITSOUND_FINISH,
    TYPE_CIRCLE,
    TYPE_SLIDER,
    HitObject,
)
from osu_io.timing import (
    TimingPoint,
    active_point_at,
    active_uninherited_at,
    sv_at,
    parse_timing_line,
    serialize_timing_point,
    sorted_by_time,
)

INDEX_VERSION = 1

DEFAULT_GIMMICK_BPM = 60000.0
DEFAULT_SPACING_MS = 1
DEFAULT_KAT_SPACING1_MS = 1
DEFAULT_KAT_SPACING2_MS = 3
DEFAULT_KAT_SPACING3_MS = 5
DEFAULT_FAKE_SLIDER_LENGTH = -0.001

FAKE_SLIDER_MAX_LENGTH = 0.001


DEFAULT_ANTI_LINES_PER_BEAT = 36
DEFAULT_ANTI_DON_TICKS = 1
DEFAULT_ANTI_KAT_TICKS = 2

ANTI_WALL_ANCHOR_OFFSET_MS = 2
ANTI_RESTORE_OFFSET_MS = 1
ANTI_RESTORE_METER = 999

DEFAULT_HIDDEN_HIDE_BPM = 66666.0
DEFAULT_HIDDEN_WALL_BPM = 12345.0
DEFAULT_HIDDEN_BASE_SV = 0.01
DEFAULT_HIDDEN_DON_SV = 100.0 / 9900.0
DEFAULT_HIDDEN_KAT_SV = 100.0 / 9700.0
DEFAULT_HIDDEN_WINDOW_DIVISOR = 8
HIDDEN_WALL_METER = 1
HIDDEN_HIDE_METER = 999
HIDDEN_WALL_OFFSET_MS = 1
DEFAULT_RED_LINE_OFFSET_MS = 0
DEFAULT_FAKE_SLIDER_OFFSET_MS = 2
DEFAULT_SHINY_OFFSET_MS = 1
DEFAULT_SHINY_COUNT = 3
DEFAULT_FAKE_SLIDER_SV = 10.0
DEFAULT_RED_LINE_BPM = 180.0

DIRTY_BASE_BPM = 1000.0


FAKE_SLIDER_RESTORE_OFFSET_MS = 1


class GimmickConfigError(ValueError):
    """Raised for a configuration value that would produce a broken map."""


@dataclass(slots=True)
class GimmickConfig:
    """One layer's toolbox settings.

    Held per layer rather than once for the page: a barline note's red line
    spacing and a fake slider's offset are both "how many milliseconds", but
    they describe different structures and are tuned against each other (see
    `spacing_collides`), so sharing one value made changing either wrong.

    `fake_slider_length` is at or below `FAKE_SLIDER_MAX_LENGTH` on purpose --
    a slider short enough to derive no duration is what makes osu! draw the
    object without it ever being hittable, which is the whole trick. A real
    length here would silently turn every fake slider into a scoreable
    drumroll, so it is rejected rather than clamped.

    `place_notes` is the barline layer's: with it off, Don and Kat write their
    red lines and no hit object, for gimmicks that only want the barlines.
    """

    gimmick_bpm: float = DEFAULT_GIMMICK_BPM
    spacing_ms: int = DEFAULT_SPACING_MS
    kat_spacing1_ms: int = DEFAULT_KAT_SPACING1_MS
    kat_spacing2_ms: int = DEFAULT_KAT_SPACING2_MS
    kat_spacing3_ms: int = DEFAULT_KAT_SPACING3_MS
    fake_slider_length: float = DEFAULT_FAKE_SLIDER_LENGTH
    red_line_offset_ms: int = DEFAULT_RED_LINE_OFFSET_MS
    fake_slider_offset_ms: int = DEFAULT_FAKE_SLIDER_OFFSET_MS
    fake_slider_sv: float = DEFAULT_FAKE_SLIDER_SV
    fake_slider_red_line: bool = True
    fake_slider_restore_after: bool = False
    shiny_red_line: bool = True
    place_notes: bool = True
    mirror_don_lines: bool = False
    mirror_kat_lines: bool = True
    sv_offset_ms: int = 0
    red_line_bpm: float | None = None
    red_line_meter: int = 4
    shiny_offset_ms: int = DEFAULT_SHINY_OFFSET_MS
    shiny_count: int = DEFAULT_SHINY_COUNT
    shiny_bpm_multiplier: float = 1.0
    fake_slider_bpm_multiplier: float = 1.0
    restore_bpm: float | None = None
    omit_barline: bool = True
    anti_lines_per_beat: int = DEFAULT_ANTI_LINES_PER_BEAT
    anti_wall_bpm: float | None = None
    anti_don_ticks: int = DEFAULT_ANTI_DON_TICKS
    anti_kat_ticks: int = DEFAULT_ANTI_KAT_TICKS
    hidden_hide_bpm: float = DEFAULT_HIDDEN_HIDE_BPM
    hidden_wall_bpm: float = DEFAULT_HIDDEN_WALL_BPM
    hidden_base_sv: float = DEFAULT_HIDDEN_BASE_SV
    hidden_don_sv: float = DEFAULT_HIDDEN_DON_SV
    hidden_kat_sv: float = DEFAULT_HIDDEN_KAT_SV
    hidden_window_divisor: int = DEFAULT_HIDDEN_WINDOW_DIVISOR
    hide_note: bool = True
    omit_note_barline: bool = False

    def __post_init__(self) -> None:
        if self.fake_slider_length > FAKE_SLIDER_MAX_LENGTH:
            raise GimmickConfigError(
                f"Fake slider length must be at most {FAKE_SLIDER_MAX_LENGTH}")
        if self.gimmick_bpm <= 0:
            raise GimmickConfigError("Gimmick BPM must be positive")
        if self.spacing_ms < 1:
            raise GimmickConfigError("Don spacing must be at least 1 ms")
        if min(self.kat_spacing1_ms, self.kat_spacing2_ms, self.kat_spacing3_ms) < 1:
            raise GimmickConfigError("Kat spacing must be at least 1 ms")
        if len({self.kat_spacing1_ms, self.kat_spacing2_ms, self.kat_spacing3_ms}) != 3:
            raise GimmickConfigError("Kat spacings must be distinct")
        if self.fake_slider_offset_ms < 1:
            raise GimmickConfigError("Fake slider offset must be at least 1 ms")
        if self.fake_slider_sv <= 0:
            raise GimmickConfigError("Fake slider SV must be positive")
        if self.red_line_bpm is not None and self.red_line_bpm <= 0:
            raise GimmickConfigError("Red line BPM must be positive")
        if self.red_line_meter < 1:
            raise GimmickConfigError("Red line meter must be at least 1")
        if self.shiny_offset_ms < 1:
            raise GimmickConfigError("Shiny offset must be at least 1 ms")
        if self.shiny_count < 1:
            raise GimmickConfigError("Shiny note count must be at least 1")
        if self.shiny_bpm_multiplier <= 0:
            raise GimmickConfigError("Shiny BPM multiplier must be positive")
        if self.fake_slider_bpm_multiplier <= 0:
            raise GimmickConfigError("Fake slider BPM multiplier must be positive")
        if self.restore_bpm is not None and self.restore_bpm <= 0:
            raise GimmickConfigError("Red line BPM must be positive")
        if self.anti_lines_per_beat < 1:
            raise GimmickConfigError("Anti-barline density must be at least 1 line per beat")
        if self.anti_wall_bpm is not None and self.anti_wall_bpm <= 0:
            raise GimmickConfigError("Anti-barline barline BPM must be positive")
        if min(self.anti_don_ticks, self.anti_kat_ticks) < 1:
            raise GimmickConfigError("Anti-barline slit width must be at least 1 tick")
        if min(self.hidden_hide_bpm, self.hidden_wall_bpm) <= 0:
            raise GimmickConfigError("Hidden anti-barline BPM must be positive")
        if min(self.hidden_base_sv, self.hidden_don_sv, self.hidden_kat_sv) <= 0:
            raise GimmickConfigError("Hidden anti-barline SV must be positive")
        if self.hidden_window_divisor < 1:
            raise GimmickConfigError("Hidden anti-barline window must be at least 1/1 beat")


def spacing_collides(barline: GimmickConfig, fake_slider: GimmickConfig) -> bool:
    """Whether any of the barline layer's spacings lands on the fake slider's
    own offset.

    A barline note puts restore lines at +/- `spacing_ms` (Don) and +/- each
    of `kat_spacing1_ms`/`kat_spacing2_ms`/`kat_spacing3_ms` (Kat); a fake
    slider puts its restore line at +`fake_slider_offset_ms`. Any one of those
    four values equalling the fake slider's offset means the two structures
    fight for the same millisecond whenever they are placed on the same snap,
    and only one uninherited point per millisecond is meaningful. Reported as a
    caution rather than enforced -- it is only wrong where they actually
    overlap, which the editor cannot know in advance.
    """
    offset = fake_slider.fake_slider_offset_ms
    return offset in (
        barline.spacing_ms,
        barline.kat_spacing1_ms,
        barline.kat_spacing2_ms,
        barline.kat_spacing3_ms,
    )


def shiny_collides(config: GimmickConfig) -> bool:
    """Whether the shiny offset lands on the fake slider's own offset.

    Both are drawn objects placed one offset after the snap, so equal offsets
    put them on the same millisecond -- and a stack of fake sliders on one
    millisecond, and which of the two an object is is read off exactly that
    distance. Equal offsets leave the editor no way to tell them apart.
    Reported as a caution rather than enforced, like `spacing_collides`.
    """
    return config.shiny_offset_ms == config.fake_slider_offset_ms






def snapshot_timing(points: list[TimingPoint]) -> list[TimingPoint]:
    """Detached copy of `points`, safe to keep while the document is edited."""
    return [point.copy() for point in points]


def looks_gimmicked(points: list[TimingPoint], threshold: float = DIRTY_BASE_BPM) -> bool:
    """Whether a snapshot appears to already contain gimmick lines.

    "Use this one" on an already-gimmicked difficulty captures that mess as its
    base timing, permanently. The editor warns on this and continues; there is
    no filtering, because a genuine 1200 BPM stream is indistinguishable from a
    gimmick line without knowing the mapper's intent.
    """
    return any(point.bpm is not None and point.bpm > threshold for point in points)


def base_bpm_at(base_timing: list[TimingPoint], time_ms: float) -> float:
    """BPM of the base snapshot at `time_ms`, for the restore lines."""
    point = active_uninherited_at(base_timing, time_ms)
    return point.bpm or 120.0




def restore_bpm_at(
    base_timing: list[TimingPoint],
    time_ms: float,
    config: GimmickConfig,
    multiplier: float = 1.0,
) -> float:
    """The BPM a structure's restore line carries.

    One place, because a barline note's bars and a fake slider's restore are
    the same line doing the same job, and they disagreed about where their BPM
    came from: the fake slider had a multiplier of the chart's BPM and the
    barline note had no dial at all. `config.restore_bpm` is the typed value
    the owner asked for; None is what both did before it existed.
    """
    if config.restore_bpm is not None:
        return config.restore_bpm
    return base_bpm_at(base_timing, time_ms) * multiplier


class GimmickPairing:
    """One remembered session: which file it edits, and its base timing.

    `reference` is the difficulty the base timing was read out of. It is asked
    for once, on entry, and remembered with the pairing, because a gimmick
    difficulty is the worst possible source for its own grid: by the second
    placement it is full of 60000 BPM lines, and every one of them restarts
    measure counting. A clean sibling difficulty keeps saying where the beats
    are however far the gimmick file drifts from them. It is kept only so the
    editor can say which file it is honouring -- the snapshot itself is stored,
    not re-read, so editing the reference later does not silently move the grid
    under an in-progress gimmick.
    """

    __slots__ = ("target", "reference", "_base_timing", "_base_lines")

    def __init__(self, target: Path, base_timing: list[TimingPoint] | None = None,
                 reference: Path | None = None, *, base_lines: list[str] | None = None) -> None:
        self.target = target
        self.reference = reference
        self._base_lines = base_lines
        self._base_timing = None if base_lines is not None else list(base_timing or [])

    @property
    def base_timing(self) -> list[TimingPoint]:
        if self._base_timing is None:
            points = [parse_timing_line(line) for line in self._base_lines or []]
            self._base_timing = [point for point in points if point is not None]
            self._base_lines = None
        return self._base_timing

    @base_timing.setter
    def base_timing(self, points: list[TimingPoint]) -> None:
        self._base_timing, self._base_lines = list(points), None

    def stored_lines(self) -> list[str]:
        """The snapshot as index text, without parsing one that was never read."""
        if self._base_lines is not None:
            return list(self._base_lines)
        return [serialize_timing_point(point, "") for point in self._base_timing]

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, GimmickPairing):
            return NotImplemented
        return ((self.target, self.reference, self.base_timing)
                == (other.target, other.reference, other.base_timing))

    def __repr__(self) -> str:
        return f"GimmickPairing({self.target!r}, reference={self.reference!r})"


def load_index(path: Path) -> dict[str, GimmickPairing]:
    """Read the pairing index, or start empty when missing or unusable.

    Same shape and failure behaviour as `song_library.load_cache`: a corrupt or
    version-mismatched file is treated as no file at all, because the worst case
    is being asked the setup question once more.
    """
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if payload.get("version") != INDEX_VERSION:
        return {}
    pairings: dict[str, GimmickPairing] = {}
    for source, entry in payload.get("pairings", {}).items():
        try:
            target = Path(entry["target"])
        except (KeyError, TypeError):
            continue
        reference = entry.get("reference")
        pairings[source] = GimmickPairing(
            target,
            reference=Path(reference) if reference else None,
            base_lines=list(entry.get("base", [])),
        )
    return pairings


def save_index(path: Path, pairings: dict[str, GimmickPairing]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": INDEX_VERSION,
        "pairings": {
            source: {
                "target": str(pairing.target),
                "reference": str(pairing.reference) if pairing.reference else None,
                "base": pairing.stored_lines(),
            }
            for source, pairing in pairings.items()
        },
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


def index_key(source: Path) -> str:
    """Absolute path of the difficulty the user entered the tab from.

    Moving the Songs folder loses every pairing, which costs one re-answer of
    the setup dialog and a fresh base snapshot.
    """
    return str(Path(source).resolve())


def difficulty_setting(document, key: str, default: float) -> float:
    """Read one [Difficulty] value out of a document's raw lines.

    `write_osu` always rewrites ApproachRate and CircleSize from its arguments,
    so copying a difficulty faithfully means handing it back the values the
    source already had rather than letting the export defaults through.
    """
    section = ""
    for line in document.lines:
        stripped = line.rstrip("\r\n").strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1]
            continue
        if section == "Difficulty" and stripped.startswith(f"{key}:"):
            try:
                return float(stripped.split(":", 1)[1].strip())
            except ValueError:
                return default
    return default


def gimmick_path_for(source: Path) -> Path:
    """`... [Oni].osu` -> `... [Oni] [Gimmick].osu`, in the same folder."""
    return Path(source).with_name(f"{Path(source).stem} [Gimmick].osu")


def gimmick_version_for(version: str) -> str:
    return f"{version} [Gimmick]"



_KIND_HITSOUND = {"regular": 0, "don": 0, "kat": HITSOUND_CLAP}

_SLIDER_HITSOUND = {"regular": 0, "don": 0, "kat": HITSOUND_FINISH}


def _circle(time_ms: int, hit_sound: int, x: int = 256, y: int = 192) -> HitObject:
    """A plain, hittable taiko note."""
    return HitObject(
        x=x, y=y, time=time_ms, type=TYPE_CIRCLE, hit_sound=hit_sound,
        hit_sample="0:0:0:0:",
    )


def fake_slider(
    time_ms: int,
    base_timing: list[TimingPoint],
    config: GimmickConfig,
    *,
    kind: str = "regular",
    x: int = 256,
    y: int = 192,
    shiny: bool = False,
    copies: int | None = None,
    big: bool = False,
) -> tuple[list[TimingPoint], list[HitObject]]:
    """A drumroll of negative length -- what draws without ever being hittable.

    Three structures share this builder, because everything about the drawn
    object -- its shape, its offsets, which kind gets the finisher bit -- is
    identical between them, and only the timing points that shape it differ.
    Which one is built is read off `kind` and `shiny`:

    * **plain fake slider** (`kind="regular"`, not shiny) -- no note, so
      nothing to hide. One red line, on the slider itself, `fake_slider_offset_ms`
      after the snap and retimed by `fake_slider_bpm_multiplier`. There is no
      squash: a squash exists to hide a hittable note, and this structure does
      not have one.
    * **shiny** (`shiny=True`) -- a glow around a note that *stays visible*, so
      squashing it is not an option: that would delete the very note the glow
      decorates. Its red line sits on the snap itself, retimed by
      `shiny_bpm_multiplier`, and that is the whole structure: no green line.
      Written only when `shiny_red_line` is on -- see that field for what
      dropping it costs. `shiny_count` sliders, the stack that reads as
      white, sit `shiny_offset_ms` later, beside the note rather than on it.
      With a Don/Kat `kind` a real, hittable note is written on the snap as
      well, undisturbed by any of this.
    * **Don / Kat, not shiny** -- the one case that deliberately hides its
      note. A gimmick-BPM line squashes the snap to nothing; an SV line on top
      of it (`fake_slider_sv`) -- the uninherited point has just reset SV to
      1.0x, so this is a green line stacked after the red one -- takes the
      already-squashed note the rest of the way off screen; and the chart's
      own BPM comes back `fake_slider_offset_ms` later (retimed by
      `fake_slider_bpm_multiplier`), which is exactly where the fake slider --
      small for Don, big (finisher bit) for Kat -- is the only thing left to
      look at.

    **No structure here carries the chart's own SV.** The only green line left
    is the Don/Kat `fake_slider_sv`, which is the gimmick's own number and
    exists to finish taking an already-squashed note off screen -- so it is
    written only when `hide_note` is on, and dropped with the squash when it is
    off. A fake slider is decoration: inheriting the speed of whichever section
    it was dropped in made identical structures scroll differently.

    Wherever there is a green line, it is always written *after* the red line
    sharing its millisecond: osu! resolves a shared timestamp by file order,
    and an uninherited point resets SV to 1.0x, so the other way round would
    silently cancel it.

    `big` is Shift-placement, exactly the finisher bit a Shift-clicked Don or
    Kat gets in a normal chart -- here it makes the drawn object the big one.
    Only `kind="regular"` (the plain fake slider and the shiny both) honours
    it: a Don or Kat already spends that bit saying which of the two it is
    (see `_SLIDER_HITSOUND`), so its size is not free to mean anything else.

    `copies` overrides the slider count for one call; otherwise it is
    `shiny_count` for a shiny and 1 otherwise. The note, where there is one, is
    what the player hits; the fake slider is the decoration next to it, which
    is why it cannot share the note's millisecond -- two hit objects on one
    timestamp leaves one of them permanently invisible.

    None of this takes the red-line placement offset -- that belongs to the
    plain red-line tool alone.
    """
    if kind not in _KIND_HITSOUND:
        raise GimmickConfigError(f"Unknown fake slider kind: {kind!r}")
    time_ms = int(time_ms)
    if copies is None:
        copies = config.shiny_count if shiny else 1
    copies = max(1, int(copies))
    omit = config.omit_barline

    if shiny:
        slider_at = time_ms + config.shiny_offset_ms
        if config.shiny_red_line:
            red_bpm = base_bpm_at(base_timing, time_ms) * config.shiny_bpm_multiplier
            points = [TimingPoint.uninherited_at(time_ms, red_bpm, omit_first_barline=omit)]
        else:
            points = []
    elif kind == "regular":
        slider_at = time_ms + config.fake_slider_offset_ms
        if config.fake_slider_red_line:
            bpm = restore_bpm_at(
                base_timing, slider_at, config, config.fake_slider_bpm_multiplier)
            points = [TimingPoint.uninherited_at(slider_at, bpm, omit_first_barline=omit)]
            if config.fake_slider_restore_after:
                points.append(TimingPoint.uninherited_at(
                    slider_at + FAKE_SLIDER_RESTORE_OFFSET_MS,
                    base_bpm_at(base_timing, slider_at + FAKE_SLIDER_RESTORE_OFFSET_MS),
                    omit_first_barline=omit,
                ))
        else:
            points = []
    else:
        slider_at = time_ms + config.fake_slider_offset_ms
        restore_bpm = restore_bpm_at(
            base_timing, slider_at, config, config.fake_slider_bpm_multiplier)
        points = [
            TimingPoint.uninherited_at(
                time_ms,
                config.gimmick_bpm if config.hide_note
                else base_bpm_at(base_timing, time_ms),
                omit_first_barline=omit or not config.hide_note,
            ),
            *(
                [TimingPoint.inherited_at(time_ms, config.fake_slider_sv)]
                if config.hide_note else []
            ),
            TimingPoint.uninherited_at(slider_at, restore_bpm, omit_first_barline=omit),
        ]

    slider_hitsound = _SLIDER_HITSOUND[kind]
    if big and kind == "regular":
        slider_hitsound |= HITSOUND_FINISH

    notes = [] if kind == "regular" else [_circle(time_ms, _KIND_HITSOUND[kind])]
    notes.extend(
        HitObject(
            x=x, y=y, time=slider_at, type=TYPE_SLIDER, hit_sound=slider_hitsound,
            extras=(f"L|{x + 100}:{y}", "1", format_length(config.fake_slider_length)),
            hit_sample="0:0:0:0:",
        )
        for _ in range(copies)
    )
    return points, notes


def format_length(length: float) -> str:
    """Keep -1 as "-1" rather than "-1.0"; osu! reads both, mappers read one."""
    return str(int(length)) if length == int(length) else repr(float(length))


def barline_note(
    time_ms: int,
    base_timing: list[TimingPoint],
    config: GimmickConfig,
    *,
    kind: str = "don",
) -> tuple[list[TimingPoint], list[HitObject]]:
    """A note drawn out of barlines: one gimmick BPM line plus mirrored restores.

    Every uninherited point emits a barline at its own time, so the count of
    restore lines is the count of bars drawn. Don is a single pair, at
    +/-`spacing_ms`; kat is three pairs, at +/-`kat_spacing1_ms`,
    +/-`kat_spacing2_ms` and +/-`kat_spacing3_ms`, independently of each other
    and of Don's own spacing -- which is what makes kat read as the wider note,
    and what lets a mapper hand-layer several structures on one millisecond
    region without a shared "n" forcing their widths apart in lockstep. Whether
    each kind is mirrored at all is `mirror_don_lines` / `mirror_kat_lines`,
    separately for the same reason.

    With `place_notes` on (the default) a real, hittable note goes on the snap
    as well, so the drawn bars are something the player actually plays. Off, the
    bars are all that is written -- for gimmicks that use them as scenery.

    The gimmick line always lands exactly on `time_ms` -- the placement offset
    does not apply here.
    """
    if kind == "don":
        spacings = (config.spacing_ms,)
        mirrored = config.mirror_don_lines
    elif kind == "kat":
        spacings = (
            config.kat_spacing1_ms, config.kat_spacing2_ms, config.kat_spacing3_ms,
        )
        mirrored = config.mirror_kat_lines
    else:
        raise GimmickConfigError(f"Unknown barline note kind: {kind!r}")

    offsets = (
        [-value for value in spacings] + list(spacings) if mirrored
        else list(spacings)
    )

    time_ms = int(time_ms)
    points = [
        TimingPoint.uninherited_at(
            time_ms, config.gimmick_bpm, omit_first_barline=config.omit_note_barline,
        ) if config.hide_note
        else TimingPoint.uninherited_at(
            time_ms, base_bpm_at(base_timing, time_ms), omit_first_barline=True,
        )
    ]
    for offset in offsets:
        at = time_ms + offset
        points.append(
            TimingPoint.uninherited_at(at, restore_bpm_at(base_timing, at, config)))
    points.sort(key=lambda point: point.time)
    notes = [_circle(time_ms, _KIND_HITSOUND[kind])] if config.place_notes else []
    return points, notes


def keep_sv(points: list[TimingPoint], model, at_note: float | None = None) -> list[TimingPoint]:
    """A green line after every red line in `points`, at the chart's SV there.

    Every structure is red lines, and each resets SV to 1.0x for whatever
    follows it -- bars, the note, the wall. This writes the chart's own speed
    back on the same millisecond, read from `model` (`sv_curves.SvModel`):
    exactly what osu! read at a note, the chart's curve between notes where
    the chart changed speed. Placed straight after its red line, since osu!
    resolves a shared millisecond by file order. A green line the builder
    already put on that millisecond is replaced rather than stacked.

    `at_note`: the structure is one object drawn around that note, so every
    line of it takes the *note's* value. Read per line, a barline note right
    after a break wrote its leading bars (T-5..T-1) at the speed before the
    break and the rest at the note's, and the bars came apart (owner,
    2026-10-09, Darling Game Over Love at 50841ms). Its first element is in
    effect where the ramp toward the note ends.
    """
    reds = [point for point in points if point.uninherited]
    taken = {round(point.time) for point in reds}
    kept = [point for point in points
            if point.uninherited or round(point.time) not in taken]
    result: list[TimingPoint] = []
    for point in sorted_by_time(kept):
        result.append(point)
        if point.uninherited:
            result.append(TimingPoint.inherited_at(
                point.time, model.value_at(point.time if at_note is None else at_note)))
    return result


def anti_barline(
    notes: list[HitObject],
    start_ms: float,
    end_ms: float,
    base_timing: list[TimingPoint],
    config: GimmickConfig,
    model=None,
) -> list[TimingPoint]:
    """`barline_note` in negative: a solid wall of bars with the notes as gaps.

    A barline note draws bars *around* a note. This packs the lane with bars
    until it reads as one white sheet and takes bars *away* where each note is,
    so every note is a black slit travelling in the sheet -- the exact inverse
    of a barline. `mekurume [eclosion]` 1:52.5-2:15.7 is the reference.

    Two structures, and they only work together:

    * **The wall.** One uninherited point every `beat / anti_lines_per_beat`,
      each carrying `anti_wall_bpm` -- or the chart's own where that is None.
      A BPM below the chart's is what packs the bars tighter than their
      millisecond spacing alone would: an uninherited point's BPM is its scroll
      speed, so a third of it draws the same lines a third as far apart. It
      also has to keep `beat_length x meter` longer than the tick spacing, or
      a wall line emits a *second* barline before the next one arrives -- which
      the chart's own BPM and anything slower does with room to spare.
    * **The notes.** Per note, a squash line on its own millisecond and a
      restore one after it. The squash makes the note scroll 392px/ms, which is
      to say invisible; the restore hands the chart's BPM back with a meter
      long enough that it never emits a bar of its own. **Both carry
      omit-first-barline**, and that is the whole subtlety -- each is a red
      line, and without the flag each would stamp a bar in the middle of the
      slit it exists to open. With `hide_note` off there is no squash and so
      nothing to restore: one line, the chart's own BPM, same flag and same
      meter, and the note travels through its own slit in plain sight.

    The slit itself is the wall ticks nearest the note, left out. Its width is
    the note's *colour* (`anti_don_ticks` / `anti_kat_ticks`), because the note
    is invisible and there is nothing else to read one off. Centred on the
    note, since the note's own two lines sit in the middle of the hole.

    Only plain circles are converted. A finisher, a drumroll and a spinner are
    all left exactly as they are: a finisher is marked some other way (the
    reference section uses a fake slider on the six downbeats), and a body that
    lasts longer than a slit has nothing to be a slit of.

    Returns timing points only. The notes are the chart's own and are not
    rewritten -- being converted here changes nothing about what is played.

    With `model` (`sv_curves.SvModel`, the experimental conversion) every
    line's speed is the chart's own curve rather than its step: the wall's
    green lines follow the sweep between notes, and the note's own lines get
    one too, so a visible note keeps the speed it had (`keep_sv`).
    """
    eligible = sorted(
        (note for note in notes if note.is_circle and not note.is_finisher),
        key=lambda note: note.time,
    )
    if not eligible:
        return []
    full_timing = base_timing
    base_timing = [point for point in sorted_by_time(base_timing) if point.uninherited] or base_timing

    def step_at(time_ms: float) -> float:
        """Tick spacing at `time_ms`. Read per tick rather than once for the
        range: the spacing is a fraction of a beat, so a BPM change inside the
        range has to move the wall with it or the sheet thins out over the
        second half of the section."""
        return 60000.0 / base_bpm_at(base_timing, time_ms) / config.anti_lines_per_beat

    def slit_of(note) -> int:
        return config.anti_kat_ticks if note.is_kat else config.anti_don_ticks

    def reach_of(note) -> int:
        """Ticks the wall runs past an edge note. The slit fills nearer side
        first, so one side gives up at most half of it rounded up, and one bar
        has to be left beyond that. From 2 ticks up the slit's own width
        already covers both; a 1-tick slit reached one tick, the slit took it,
        and the last note had no sheet after it."""
        slit = slit_of(note)
        return max(slit, -(-slit // 2) + 1)

    first, last = eligible[0], eligible[-1]
    wall_start = max(0.0, min(start_ms, first.time - reach_of(first) * step_at(first.time)))
    wall_end = max(end_ms, last.time + reach_of(last) * step_at(last.time))

    anchor = float(round(first.time) + ANTI_WALL_ANCHOR_OFFSET_MS)
    positions = []
    at = anchor
    while at >= wall_start:
        positions.append(at)
        at -= step_at(at)
    positions.reverse()
    at = anchor + step_at(anchor)
    while at <= wall_end:
        positions.append(at)
        at += step_at(at)

    ticks: list[int] = []
    for at in positions:
        tick = round(at)
        if not ticks or tick != ticks[-1]:
            ticks.append(tick)
    if not ticks:
        return []

    dropped: set[int] = set()
    for note in eligible:
        wanted = config.anti_kat_ticks if note.is_kat else config.anti_don_ticks
        after = bisect_left(ticks, note.time)
        before = after - 1
        for _ in range(wanted):
            if before >= 0 and (
                after >= len(ticks)
                or note.time - ticks[before] <= ticks[after] - note.time
            ):
                dropped.add(before)
                before -= 1
            elif after < len(ticks):
                dropped.add(after)
                after += 1
            else:
                break

    points: list[TimingPoint] = []
    for index, at in enumerate(ticks):
        if index in dropped:
            continue
        points.append(TimingPoint.uninherited_at(
            at,
            config.anti_wall_bpm if config.anti_wall_bpm is not None
            else base_bpm_at(base_timing, at),
        ))
        points.append(TimingPoint.inherited_at(
            at, model.value_at(at) if model is not None else sv_at(full_timing, at)))
    for note in eligible:
        time_ms = round(note.time)
        if not config.hide_note:
            points.append(TimingPoint.uninherited_at(
                time_ms, base_bpm_at(base_timing, time_ms),
                meter=ANTI_RESTORE_METER, omit_first_barline=True,
            ))
            continue
        restore_at = time_ms + ANTI_RESTORE_OFFSET_MS
        points.append(TimingPoint.uninherited_at(
            time_ms, config.gimmick_bpm, omit_first_barline=True,
        ))
        points.append(TimingPoint.uninherited_at(
            restore_at, base_bpm_at(base_timing, restore_at),
            meter=ANTI_RESTORE_METER, omit_first_barline=True,
        ))
    if model is not None:
        converted = {round(note.time) for note in eligible}
        for note in notes:
            at = round(note.time)
            if start_ms <= note.time <= end_ms and at not in converted:
                points.append(TimingPoint.inherited_at(at, model.value_at(at)))
        return keep_sv(points, model)
    points.sort(key=lambda point: point.time)
    return points


def hidden_anti_barline(
    notes: list[HitObject],
    start_ms: float,
    end_ms: float,
    base_timing: list[TimingPoint],
    config: GimmickConfig,
) -> list[TimingPoint]:
    """`anti_barline` with the wall drawn by osu! and the slit cut with SV.

    The classic converter writes a red line per bar and takes bars away. This
    writes **one** meter-1 red line and lets osu! emit every bar of the wall
    from it, then opens each note's slit by raising SV for a fraction of a beat
    after the note -- see the constants above for why a velocity change is a
    gap. Four lines per note against the other one's hundreds, and the slit
    grows with distance instead of being a fixed number of pixels.

    Per plain circle at `T`:

        T,   hide BPM,  meter 999, omit-first-barline   # the note, gone
        T+1, wall BPM,  meter 1                         # the sheet, resumed
        T+1, SV = Don's or Kat's                        # the slit opens
        T+1/n beat, SV = the base                       # and closes again

    Both the hide line and the wall line are red lines and would each stamp a
    bar of their own; the hide line carries omit-first-barline for that reason
    and the wall line deliberately does not -- its bar is the first bar of the
    resumed sheet.

    Only plain circles are converted, the same rule and for the same reasons as
    `anti_barline`: a finisher is marked some other way and a body outlasting
    its own slit has nothing to be a slit of.

    Returns timing points only -- the notes are the chart's own and still play
    exactly as they did.
    """
    eligible = sorted(
        (note for note in notes if note.is_circle and not note.is_finisher),
        key=lambda note: note.time,
    )
    if not eligible:
        return []

    def beat_at(time_ms: float) -> float:
        return 60000.0 / base_bpm_at(base_timing, time_ms)

    first, last = eligible[0], eligible[-1]
    wall_start = round(min(start_ms, first.time - beat_at(first.time)))

    points: list[TimingPoint] = [
        TimingPoint.uninherited_at(
            wall_start, config.hidden_wall_bpm, meter=HIDDEN_WALL_METER,
        ),
        TimingPoint.inherited_at(wall_start, config.hidden_base_sv),
    ]
    for note in eligible:
        time_ms = round(note.time)
        wall_at = time_ms + HIDDEN_WALL_OFFSET_MS
        restore_at = max(
            wall_at + 1, round(time_ms + beat_at(time_ms) / config.hidden_window_divisor)
        )
        points.append(TimingPoint.uninherited_at(
            time_ms,
            config.hidden_hide_bpm if config.hide_note
            else base_bpm_at(base_timing, time_ms),
            meter=HIDDEN_HIDE_METER, omit_first_barline=True,
        ))
        points.append(TimingPoint.uninherited_at(
            wall_at, config.hidden_wall_bpm, meter=HIDDEN_WALL_METER,
        ))
        points.append(TimingPoint.inherited_at(
            wall_at, config.hidden_kat_sv if note.is_kat else config.hidden_don_sv,
        ))
        points.append(TimingPoint.inherited_at(restore_at, config.hidden_base_sv))

    wall_end = max(end_ms, last.time + beat_at(last.time))
    closing = active_uninherited_at(base_timing, wall_end)
    measure = closing.beat_length * max(1, closing.meter)
    at = closing.time
    if measure > 0:
        at += math.ceil((wall_end - closing.time) / measure) * measure
    points.append(TimingPoint.uninherited_at(
        max(round(at), points[-1].time + 1),
        60000.0 / closing.beat_length,
        meter=max(1, closing.meter),
    ))
    points.sort(key=lambda point: point.time)
    return points


def sv_restore_point(
    points: list[TimingPoint],
    time_ms: float,
    restore_at: float,
) -> TimingPoint:
    """Green line re-stating the SV in force at `time_ms`, at `restore_at`.

    A gimmick's uninherited lines reset SV to 1.0x, which silently drops the
    chart's scroll speed for everything after them. This hands that speed back.

    Written even when the chart was already at 1.0x by its own timing. The line
    changes nothing on its own then -- the uninherited point it follows has just
    said 1.0x -- but it is the handle the SV layer for that structure is made of:
    a layer matches its green lines by exact millisecond, so with nothing there
    it has no line to show, drag or generate from. Writing one that agrees with
    the timing beats making the user place one by hand before they can edit it.

    **The fake slider layer no longer asks for one.** It carries no SV from the
    chart in any form, so `_gimmick_commands` skips this call for it -- which
    does cost layer 5 the handles described above, deliberately. Everything
    still calling this (the barline structures, the plain red line tool) is
    unaffected.
    """
    active = active_point_at(sorted_by_time(points), time_ms)
    if active is None:
        return TimingPoint.inherited_at(restore_at, 1.0)
    return TimingPoint.inherited_at(
        restore_at,
        1.0 if active.uninherited else active.sv_multiplier,
        template=active,
    )


def carry_active_state(points: list[TimingPoint], document_points: list[TimingPoint]) -> list[TimingPoint]:
    """Carry the map's state at each point's time onto that point.

    Two fields live on the timing point rather than on a span, so whichever
    point is active at a millisecond decides them for everything after it until
    the next one:

    * **Kiai.** Every line a gimmick writes inside a kiai section has to say
      so, or the first one silently ends the section -- which is what made a
      gimmick placed in a chorus switch the chorus off.
    * **Hitsound volume.** A generated line carries `TimingPoint`'s default of
      100% unless told otherwise, so a structure placed inside a quiet section
      used to slam it back to full volume for the rest of that section.

    Applied to the built points rather than passed into each builder: it is the
    same rule for red lines, green lines and every structure, and the state it
    reads is the live document's, which the builders deliberately do not see.
    """
    ordered = sorted_by_time(document_points)
    for point in points:
        active = active_point_at(ordered, point.time)
        if active is None:
            continue
        if active.kiai:
            point.set_kiai(True)
        point.volume = active.volume
    return points


def red_line(
    time_ms: int,
    bpm: float,
    config: GimmickConfig,
) -> tuple[list[TimingPoint], list[HitObject]]:
    """The plain red-line tool: one uninherited point at snap + offset.

    This is the only tool the placement offset applies to. Nudging it off the
    snap is how a gimmick avoids sharing a millisecond with the real chart's own
    timing line, since only one uninherited point per millisecond is meaningful.

    `bpm` is the base timing's own BPM at that millisecond -- what the caller
    reads when the layer is configured to leave it alone. `red_line_bpm`
    overrides it: an uninherited point's BPM *is* its scroll speed, so a typed
    value is a standalone speed change with no green line involved.
    `red_line_meter` is where its bars fall, since osu! takes meter from the
    uninherited point in force and a line written at 4/4 re-bars the rest of
    the chart whether the mapper meant it to or not.
    """
    at = int(time_ms) + config.red_line_offset_ms
    return [TimingPoint.uninherited_at(
        at, config.red_line_bpm or bpm, meter=config.red_line_meter
    )], []




def oscillating_series(
    base: float,
    difference: float,
    count: int,
    ease,
    *,
    per_pair: bool = False,
) -> list[float]:
    """SV values fanning out from `base`, alternating side.

    Index 0 sits on the base and `difference` is always the *total* amplitude
    reached by the last point. What the caller chooses is how fast the fan
    opens, and both modes are available on every growth function:

    * **per point** (default) -- the amplitude advances on every point, so the
      two sides peak at different widths::

          base 1.40, difference 0.12, exp1.6, 7 points ->
          1.400  1.407  1.379  1.440  1.337  1.490  1.280

    * **per pair** -- it advances once per up/down pair, so each pair is
      symmetric about the base::

          base 1.00, difference 0.06, linear, 7 points ->
          1.00  1.02  0.98  1.04  0.96  1.06  0.94

    Linear is usually configured as a per-step value rather than a total.
    Converting that to a total is the dialog's job, so this stays one formula.

    `ease` is `gui.sv_ease` bound to a growth function; passed in rather than
    imported so this module stays free of the GUI.
    """
    if count <= 0:
        return []
    if count == 1:
        return [base]
    levels = count // 2 if per_pair else count - 1
    values = []
    for index in range(count):
        level = (index + 1) // 2 if per_pair else index
        amplitude = difference * ease(level / levels)
        sign = 1 if index % 2 else -1
        values.append(base + sign * amplitude)
    values[0] = base
    return values
