"""Reference receiver: finds the frames of one interface in a byte stream.

It does what the frame decoder and the dispatcher of a generated link do together, on top of the
reference codec, and is the oracle of the stream requests of `wireforge.differential`. The rules are
those of docs/RUNTIME.md ("Frame decoding"):

- bytes that do not start with the sync value are skipped one by one, without an error;
- a length that gives a frame shorter than header and trailer or longer than the largest frame is
  `InvalidLength`; so is, on the interfaces of `limited_messages()`, a payload size that the
  received message id cannot have. Both are found when the header is complete.
  Which messages have such limits comes from the generator (`limited_messages()`), so a stream
  comparison shows that the limits work as described, not that the right messages have them;
- a rejected frame costs one byte with `resync: true` and all remaining bytes without it;
- a complete frame with a correct checksum is consumed as a whole, whatever becomes of its payload.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from wireforge.codec import CodecError, DecodedFrame, ReferenceCodec
from wireforge.cpp_interface import limited_messages
from wireforge.layout import analyze
from wireforge.model import BUILTIN_BITS, Interface
from wireforge.nodes import entry_directions

if TYPE_CHECKING:
    from wireforge.layout import InterfaceLayout

BYTE_BITS = 8


@dataclass
class Received:
    """What a receiver made of a stream."""

    frames: list[DecodedFrame] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)  # status names, in the order of the stream
    not_for_node: int = 0
    pending: int = 0  # bytes that wait for more


@dataclass(frozen=True)
class _HeaderField:
    offset: int
    width: int

    def read(self, data: bytes, start: int, *, little: bool) -> int:
        first = start + self.offset
        return int.from_bytes(data[first : first + self.width], "little" if little else "big")


class StreamReceiver:
    """The receiver of one interface in the profile of a reference codec."""

    def __init__(self, codec: ReferenceCodec, interface: str) -> None:
        """Prepare the layout of `interface`, which must have a framing."""
        self.codec = codec
        self.interface: Interface = codec.project.interfaces[interface]
        self.framing = self.interface.framing
        if self.framing.kind == "none":
            message = f"interface {interface} has no framing: every read is one frame"
            raise ValueError(message)
        report = analyze(codec.project, codec.variant.name or None)
        self.layout: InterfaceLayout = next(
            item for item in report.profiles[0].interfaces if item.name == interface
        )
        self.little = codec.interface_settings(self.interface).endian == "little"
        self.overhead = self.layout.header_size + self.layout.trailer_size
        self.way = entry_directions(codec.project, self.interface)
        self.sync, self.sync_value = self._role("sync"), 0
        for item in self.interface.header or ():
            if item.role == "sync" and isinstance(item.const, int):
                self.sync_value = item.const
        self.length = self._role("payload_length")
        self.identifier = self._role("message_id")
        self.sizes = self._payload_sizes()

    def _role(self, role: str) -> _HeaderField | None:
        offset = 0
        for item in self.interface.header or ():
            enum = self.codec.project.enums.get(item.type)
            width = (item.bits or BUILTIN_BITS[enum.type if enum else item.type]) // BYTE_BITS
            if item.role == role:
                return _HeaderField(offset, width)
            offset += width
        return None

    def _payload_sizes(self) -> dict[int, tuple[int, int | None]]:
        """Return message id -> smallest and largest payload, for the ids that have limits."""
        present = {item.name: item for item in self.layout.messages}
        return {
            item.identifier: (
                present[item.name].payload_min if item.minimum else 0,
                present[item.name].payload_max if item.maximum else None,
            )
            for item in limited_messages(self.codec.project, self.interface)
            if item.name in present
        }

    def _frame_size(self, data: bytes, start: int) -> int | None:
        """Return the size of the frame that starts at `start`, None when its length is wrong."""
        if self.framing.kind == "fixed" or self.length is None:
            return self.layout.max_frame
        value = self.length.read(data, start, little=self.little)
        extra = {
            "payload": self.overhead,
            "payload_and_trailer": self.layout.header_size,
            "frame": 0,
        }
        size = value + extra[self.framing.length_counts]
        if not self.overhead <= size <= self.layout.max_frame:
            return None
        if self.identifier is not None:
            identifier = self.identifier.read(data, start, little=self.little)
            low, high = self.sizes.get(identifier, (0, None))
            payload = size - self.overhead
            if payload < low or (high is not None and payload > high):
                return None
        return size

    def _dispatch(self, frame: bytes, result: Received) -> None:
        try:
            decoded = self.codec.decode_frame(self.interface.name, frame)
        except CodecError as error:
            result.errors.append(error.status)
            return
        if self.way[decoded.message] == "send":
            result.not_for_node += 1
        else:
            result.frames.append(decoded)

    def receive(self, data: bytes) -> Received:
        """Return what the receiver delivers and rejects when `data` arrives, in any chunks.

        Without `resync` the result of a generated link depends on the chunks, because a rejected
        frame drops what has arrived so far; here everything has arrived.
        """
        result = Received()
        start = 0
        while len(data) - start >= max(self.layout.header_size, 1):
            sync = self.sync
            if sync is not None and sync.read(data, start, little=self.little) != self.sync_value:
                start += 1
                continue
            size = self._frame_size(data, start)
            if size is not None and len(data) - start < size:
                break
            status = "InvalidLength"
            if size is not None:
                frame = data[start : start + size]
                if self.codec.frame_checksum_matches(self.interface.name, frame):
                    self._dispatch(frame, result)
                    start += size
                    continue
                status = "ChecksumMismatch"
            result.errors.append(status)
            start = start + 1 if self.framing.resync else len(data)
        result.pending = len(data) - start
        return result
