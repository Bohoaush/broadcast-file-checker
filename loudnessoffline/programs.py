"""Audio programmes: the units that are measured, judged and processed.

A programme is a normal audio stream, a stereo pair built from two mono tracks
(e.g. tracks 1+2 of an XDCAM / broadcast MXF with 8 mono tracks), or a pair of
channels inside one multichannel stream (e.g. an 8-channel AES3 stream).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from .ffmpeg import FFmpegError, channel_layouts
from .probe import StreamInfo

PAIRING_AUTO = "auto"
PAIRING_PAIRS = "pairs"
PAIRING_STREAMS = "streams"
PAIRINGS = {
    PAIRING_AUTO: "Auto (mono tracks → pairs)",
    PAIRING_PAIRS: "Stereo pairs (all channels)",
    PAIRING_STREAMS: "Each stream separately",
}

_KNOWN_SURROUND = re.compile(r"^(\d\.\d|quad|hexagonal|octagonal|hexadecagonal|downmix|22\.2|7\.1\.\d|5\.1\.\d)")


@dataclass
class Source:
    stream: int  # audio stream index (0:a:N)
    channels: Optional[list[int]] = None  # None = the whole stream


@dataclass
class Program:
    key: int
    label: str
    sources: list[Source] = field(default_factory=list)
    channels: int = 0
    sample_rate: int = 0

    @property
    def streams(self) -> list[int]:
        return [s.stream for s in self.sources]

    @property
    def is_mono(self) -> bool:
        return self.channels == 1

    def channel_label(self, i: int) -> str:
        """Human name of channel *i* of this programme (the source track or channel)."""
        if len(self.sources) > 1:
            src = self.sources[min(i, len(self.sources) - 1)]
            return f"A{src.stream + 1}"
        src = self.sources[0]
        if src.channels is not None and i < len(src.channels):
            return f"A{src.stream + 1} ch{src.channels[i] + 1}"
        return f"ch{i + 1}" if self.channels > 1 else f"A{src.stream + 1}"

    def describe(self, audio: dict[int, StreamInfo]) -> str:
        first = audio.get(self.sources[0].stream)
        codec = first.codec_name if first else ""
        if len(self.sources) > 1:
            return f"{codec}, {len(self.sources)} mono tracks → stereo pair"
        src = self.sources[0]
        if src.channels is not None and first:
            return f"{codec}, channels {src.channels[0] + 1}–{src.channels[-1] + 1} of {first.channels}" \
                if len(src.channels) > 1 else f"{codec}, channel {src.channels[0] + 1} of {first.channels}"
        return first.describe() if first else ""


def unknown_layout(st: StreamInfo) -> bool:
    lay = (st.channel_layout or "").strip().lower()
    return lay in ("", "unknown") or bool(re.match(r"^\d+ channels?$", lay))


def _pairable(a: StreamInfo, b: StreamInfo) -> bool:
    if a.channels != 1 or b.channels != 1 or a.sample_rate != b.sample_rate:
        return False
    la, lb = (a.language or "und"), (b.language or "und")
    # two mono tracks in different languages are separate programmes, not a stereo pair
    return la == lb or "und" in (la, lb)


def build_programs(audio: list[StreamInfo], pairing: str) -> list[Program]:
    progs: list[Program] = []

    def add(label: str, sources: list[Source], channels: int, sr: int) -> None:
        progs.append(Program(len(progs), label, sources, channels, sr))

    i = 0
    while i < len(audio):
        st = audio[i]
        n = st.type_index + 1  # 1-based track number for labels
        if pairing == PAIRING_STREAMS:
            add(f"A{n}", [Source(st.type_index)], st.channels, st.sample_rate)
            i += 1
            continue
        if st.channels == 1 and i + 1 < len(audio) and _pairable(st, audio[i + 1]):
            nxt = audio[i + 1]
            add(f"A{n}+A{nxt.type_index + 1}", [Source(st.type_index), Source(nxt.type_index)], 2, st.sample_rate)
            i += 2
            continue
        split = st.channels > 2 and (
            pairing == PAIRING_PAIRS or (pairing == PAIRING_AUTO and unknown_layout(st))
        )
        if split:
            for c in range(0, st.channels, 2):
                chans = [c, c + 1] if c + 1 < st.channels else [c]
                lbl = f"A{n} ch{c + 1}+{c + 2}" if len(chans) == 2 else f"A{n} ch{c + 1}"
                add(lbl, [Source(st.type_index, chans)], len(chans), st.sample_rate)
        else:
            add(f"A{n}", [Source(st.type_index)], st.channels, st.sample_rate)
        i += 1
    return progs


def input_graph(programs: list[Program], audio: dict[int, StreamInfo], tag: str = "") -> tuple[list[str], dict[int, str]]:
    """Filter-graph fragments that produce each programme's signal.

    Returns ``(fragments, {program key: "[label]"})``.
    """
    uses: dict[int, int] = {}
    for p in programs:
        for s in p.sources:
            uses[s.stream] = uses.get(s.stream, 0) + 1
    frags: list[str] = []
    pool: dict[int, list[str]] = {}
    for k, n in uses.items():
        if n == 1:
            pool[k] = [f"[0:a:{k}]"]
        else:
            labels = [f"[{tag}s{k}_{j}]" for j in range(n)]
            frags.append(f"[0:a:{k}]asplit={n}{''.join(labels)}")
            pool[k] = labels
    out: dict[int, str] = {}
    for p in programs:
        parts: list[str] = []
        for j, s in enumerate(p.sources):
            lbl = pool[s.stream].pop(0)
            if s.channels is not None:
                layout = "stereo" if len(s.channels) == 2 else "mono"
                mapping = "|".join(f"c{o}=c{c}" for o, c in enumerate(s.channels))
                new = f"[{tag}c{p.key}_{j}]"
                frags.append(f"{lbl}pan={layout}|{mapping}{new}")
                lbl = new
            parts.append(lbl)
        if len(parts) == 1:
            out[p.key] = parts[0]
            continue
        new = f"[{tag}in{p.key}]"
        if len(parts) == 2 and all(audio[s.stream].channels == 1 for s in p.sources):
            frags.append(f"{''.join(parts)}join=inputs=2:channel_layout=stereo:map=0.0-FL|1.0-FR{new}")
        else:
            frags.append(f"{''.join(parts)}amerge=inputs={len(parts)}{new}")
        out[p.key] = new
    return frags, out


def output_graph(programs: list[Program], processed: dict[int, str], audio: dict[int, StreamInfo],
                 tag: str = "o") -> tuple[list[str], dict[int, str]]:
    """Split processed programme signals back into the original audio streams.

    *processed* maps programme key -> label of its processed signal. Every programme
    touching a returned stream must be present. Returns ``(fragments, {stream: "[label]"})``.
    """
    frags: list[str] = []
    out: dict[int, str] = {}
    pieces: dict[int, list[tuple[int, str]]] = {}
    for p in programs:
        if p.key not in processed:
            continue
        lbl = processed[p.key]
        if len(p.sources) == 1 and p.sources[0].channels is None:
            out[p.sources[0].stream] = lbl
            continue
        if len(p.sources) == 1:
            s = p.sources[0]
            pieces.setdefault(s.stream, []).append((s.channels[0], lbl))
            continue
        # several whole streams merged into one programme: split the channels back out
        n = len(p.sources)
        split = [f"[{tag}x{p.key}_{j}]" for j in range(n)]
        frags.append(f"{lbl}asplit={n}{''.join(split)}")
        offset = 0
        for j, s in enumerate(p.sources):
            st = audio[s.stream]
            layout = _layout_for(st)
            mapping = "|".join(f"c{c}=c{offset + c}" for c in range(st.channels))
            new = f"[{tag}a{s.stream}]"
            frags.append(f"{split[j]}pan={layout}|{mapping}{new}")
            out[s.stream] = new
            offset += st.channels
    for k, parts in pieces.items():
        parts.sort()
        st = audio[k]
        new = f"[{tag}a{k}]"
        if len(parts) == 1:
            frags.append(f"{parts[0][1]}anull{new}")
            out[k] = new
            continue
        layout, names = _join_layout(st)
        maps: list[str] = []
        ch = 0
        for i, (first, _) in enumerate(parts):
            width = _piece_width(programs, k, first)
            for j in range(width):
                maps.append(f"{i}.{j}-{names[ch]}")
                ch += 1
        labels = "".join(l for _, l in parts)
        if unknown_layout(st):
            mid = f"[{tag}m{k}]"
            frags.append(f"{labels}join=inputs={len(parts)}:channel_layout={layout}:map={'|'.join(maps)}{mid}")
            ident = "|".join(f"c{c}=c{c}" for c in range(st.channels))
            frags.append(f"{mid}pan={st.channels}c|{ident}{new}")  # back to an unspecified layout
        else:
            frags.append(f"{labels}join=inputs={len(parts)}:channel_layout={layout}:map={'|'.join(maps)}{new}")
        out[k] = new
    return frags, out


def _piece_width(programs: list[Program], stream: int, first_channel: int) -> int:
    for p in programs:
        for s in p.sources:
            if s.stream == stream and s.channels and s.channels[0] == first_channel:
                return len(s.channels)
    return 1


def _join_layout(st: StreamInfo) -> tuple[str, list[str]]:
    """A named layout with the stream's channel count (its own, if known) and its channel names."""
    layouts = channel_layouts()
    if not unknown_layout(st) and st.channel_layout in layouts and len(layouts[st.channel_layout]) == st.channels:
        return st.channel_layout, layouts[st.channel_layout]
    for name, names in layouts.items():
        if len(names) == st.channels:
            return name, names
    raise FFmpegError(f"cannot rebuild a {st.channels}-channel stream")


def _layout_for(st: StreamInfo) -> str:
    if st.channels == 1:
        return "mono"
    if st.channels == 2 and unknown_layout(st):
        return "stereo"
    return st.channel_layout if not unknown_layout(st) else f"{st.channels}c"
