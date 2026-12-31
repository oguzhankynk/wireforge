"""Texts of the lifecycle documents that differ for generated C99 code.

The documents are those of `lifecycle.py`; what is here describes the shape of the C code: files,
architecture, coupling, the rules the code follows and the tests that only the C test project has.
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from wireforge import llr
from wireforge.c_names import prefix_of
from wireforge.nodes import entry_directions

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from wireforge.lifecycle import DocsContext
    from wireforge.model import Interface

OVERVIEW = (
    "The generated code has two parts. `model.h` and `model.c` hold one struct per type and "
    "message with its `_MIN_WIRE_SIZE` and `_MAX_WIRE_SIZE` macros, and functions for the messages "
    "and for the types and enums that a message or an interface uses: `_init` and `_validate` for "
    "every such struct, `_encode` and `_decode` for messages and for types that are not only part "
    "of a bit group (the struct that holds the group encodes those), and `_serialize` and "
    "`_deserialize` for messages. `_encode` and `_decode` check the values themselves; `_validate` "
    "is a separate check for the application. It is not a check that a count fits its array. "
    "`_decode` checks every count, `_encode` does not: it takes the count of a text of fixed width "
    "as it is and, for an array without `min`, also the count of a `fill` array and of a second "
    "array with the same count field. With `min` it checks the count of that second array against "
    "`min` and `max`, but not that it equals the count that is written; the same holds for an "
    "array whose count field is also used in an expression. A count given by an expression is "
    "compared with the expression, not with the maximum. The application keeps these counts within "
    "their arrays and equal to their count field (`traceability.md` lists them under Gaps).\n\n"
    "`interfaces/<interface>.h` and `.c` hold, per interface, `_encode_<Message>` for each message "
    "that is sent, the `_handler` struct of callbacks the application fills, `_dispatch_frame`, "
    "which finds the message of a complete frame and hands it to the callbacks, and the `_link` "
    "that joins them to a transport and owns its buffers. A unit (`nodes`) that only receives on "
    "an interface has no encoder there, and one that only sends has no message callbacks. Every "
    "global function, type and macro starts with the prefix of the project, except the include "
    "guards.\n\n"
    "The runtime library (`wireforge/c/`) supplies `wf_encoder` and `wf_decoder` (a sticky "
    "error), `wf_link` and, for interfaces with framing, `wf_frame_decoder`. Nothing allocates "
    "memory. A link is used by one thread at a time."
)

REQUIREMENT_NAMES = (
    "The texts are the same for C++ and C and use the C++ names: the status `OutOfRange` is "
    "`WF_OUT_OF_RANGE` in C, the handler function `on<Message>Received` is the callback "
    "`on_<Message>_received` and `on<Message>Raw` is `on_<Message>_raw`."
)
RUNTIME_NOTE = (
    "The Runtime column is empty: the requirements of the runtime library "
    "(runtime/requirements.yaml) are those of its C++ headers, the C runtime has none."
)

CODE_RULES = (
    (
        "Compiled by GCC and Clang as C99 with `-Wall -Wextra -Wpedantic -Wconversion "
        "-Wsign-conversion -Wcast-qual -Wstrict-prototypes -Wmissing-prototypes` and more; the "
        "generated test project fails on any warning."
    ),
    (
        "No dynamic memory: in the generated test project `malloc`, `calloc`, `realloc` and "
        "`free` do not link."
    ),
    (
        "Fixed-capacity arrays only; all sizes are known at compile time, and the generated tests "
        "check them against the layout analysis."
    ),
    (
        "Every global function, type and macro starts with the prefix of the project, except the "
        "include guards."
    ),
)
CODE_EVIDENCE = (
    (
        "`no_heap.md`",
        "no allocation symbol in the C objects of any model in the WireForge repository",
    ),
    (
        "Coverage of the generated tests (`wireforge test --language c --coverage`)",
        "line, branch and function coverage of `model.c` and the interface sources",
    ),
    (
        "Generated tests",
        "the C functions agree with the reference codec on every generated case",
    ),
)
RULES_NOT_PROVIDED = (
    "No external rule checker results provided. docs/CODING_RULES.md describes the generated C++ "
    "code and the C++ runtime, not the C code; a conformance claim needs the results of a licensed "
    "checker, which `--rule-findings` takes."
)
REVIEW_CODE = (
    "The generated code was reviewed against the low-level requirements (sample or full).",
    "The user code behind custom checksums was reviewed.",
)

# Procedure and expected result of a golden test; `@` is the number of bytes of the frame.
GOLDEN = {
    "both": (
        (
            "Serialize the golden value, compare payload and frame with the golden bytes, loop the "
            "frame back through the link."
        ),
        "encodes to the golden frame (@ bytes) and is delivered unchanged",
    ),
    "send": (
        (
            "Serialize the golden value, compare payload and frame with the golden bytes, send the "
            "message through the link."
        ),
        "encodes to the golden frame (@ bytes), which the link sends",
    ),
    "receive": (
        (
            "Serialize the golden value, compare the payload with the golden bytes, give the "
            "golden frame to the link."
        ),
        "encodes to the golden payload; the golden frame (@ bytes) is delivered with it",
    ),
}
DEFAULTS_PROCEDURE = "Validate and serialize a value set by `_init`."
# Procedure and expected result of the tests that differ from those of the C++ code.
INTERFACE_TESTS = {
    "DispatchesEveryMessage": (
        "Send the pattern frame of every message the unit receives through the link.",
        "every message reaches its callback once, no errors",
    ),
    "EncodeFrameNeedsRoom": (
        "Encode the frame of every message the unit sends into buffers that cannot hold it.",
        "WF_BUFFER_TOO_SMALL and size 0",
    ),
    "RejectsBrokenFrames": (
        (
            "Change a byte of a header constant that no frame decoder checks and, without a frame "
            "decoder, of the checksum in the frame of every message the unit receives; give the "
            "frames to the dispatcher."
        ),
        "WF_CONST_MISMATCH or WF_CHECKSUM_MISMATCH, no message delivered",
    ),
    "DeliversRawBytesWithoutDecoding": (
        "Send the pattern frames the unit receives to raw callbacks that only take the bytes.",
        "raw frame and payload match, nothing decoded",
    ),
    "RawCanForwardToDecoder": (
        "Send a pattern frame to a handler whose raw callback forwards to the default one.",
        "one raw and one decoded delivery",
    ),
    "IgnoresMessagesWithoutCallbacks": (
        "Dispatch every pattern frame the unit receives to a handler without callbacks.",
        "WF_OK for every frame",
    ),
    "RejectsFramesShorterThanTheirOverhead": (
        "Dispatch a frame one byte shorter than header and trailer.",
        "WF_TRUNCATED, no message delivered",
    ),
    "RejectsUnknownMessageId": (
        "Dispatch a pattern frame whose id is of no message of the interface.",
        "WF_UNKNOWN_MESSAGE_ID, on_unhandled gets the frame, nothing delivered",
    ),
    "NotForThisUnit": (
        "Send the pattern frames of the messages the unit only sends to the unit itself.",
        "on_unhandled gets every frame (WF_NOT_FOR_THIS_NODE), no frame and no error counted",
    ),
    "SendsThroughTheLink": (
        "Send the default value of every message the unit sends through the link.",
        "WF_OK and one frame sent per message; an error for a default that cannot be encoded",
    ),
    "CountsMessages": (
        "Receive every received message once, send every sent message once, then reset.",
        "each counter is 1 (0 for a default that cannot be encoded), then 0 after the reset",
    ),
    "WireSize": (
        "Compile-time assertion of header, trailer, payload, frame and buffer sizes.",
        "sizes equal the layout analysis",
    ),
}
ROBUST_INTERFACE_TESTS = ("RejectsFramesShorterThanTheirOverhead", "RejectsUnknownMessageId")
RAW_DECODE_ERROR = (
    "Offer a payload that fails to decode to the default raw callback.",
    "the decode status is returned, on_unhandled gets the frame and nothing is delivered",
)
MESSAGE_TESTS = {
    "PatternRoundTrip": (
        "Serialize the pattern value, compare with its bytes and deserialize them again.",
        "the bytes of the reference codec and the same value",
    ),
    "SerializeNeedsRoom": (
        "Serialize the default value into a buffer without room.",
        "WF_BUFFER_TOO_SMALL and size 0",
    ),
}
# What gets to `on_unhandled`; its comment in the generated header says the same.
UNHANDLED = (
    "valid frame that reaches no received callback, with the reason: an unknown message id, a "
    "message this unit only sends, or a payload the default raw callback could not decode. Frames "
    "that the frame decoder or the check of header constants and checksum rejects do not come "
    "here, nor does a message that is ignored because its received callback is null"
)
CHECKSUM_TEST = (
    "Compute the checksum of the ASCII text 123456789 and of no bytes.",
    "the values of the reference codec",
)
PHYSICAL_TEST = (
    "Set the physical value of the field inside and beyond its range and read it back.",
    "the nearest raw value; a value that does not fit is refused and leaves the field unchanged",
)


def file_role(ctx: DocsContext, name: str) -> str:
    """Return what a generated C file is for."""
    if name.endswith("/model.h"):
        return "Types, enums, messages, wire size macros and the declarations of `model.c`."
    if name.endswith("/model.c"):
        return "Defaults, validation, encode, decode and checksums."
    if name.endswith(".h"):
        return "Ids, sizes, handler and link of one interface and the declarations of its source."
    interface = ctx.project.interfaces[PurePosixPath(name).stem]
    encoders = "Frame encoders, dispatcher" if _sent(ctx, interface) else "Dispatcher"
    return f"{encoders} and link of one interface."


def _sent(ctx: DocsContext, interface: Interface) -> list[str]:
    ways = entry_directions(ctx.project, interface)
    return [name for name, way in ways.items() if way != "receive"]


def data_coupling(
    ctx: DocsContext, interface: Interface, verified: Callable[..., str]
) -> list[Sequence[object]]:
    """Return the data coupling rows of one interface, as its code is generated for the unit."""
    prefix = f"{prefix_of(ctx.project)}_{interface.name}"
    ways = entry_directions(ctx.project, interface)
    into = (
        "`receive` of `wf_transport` into the receive ring, frames from there by `wf_frame_decoder`"
        if interface.framing.kind != "none"
        else "`receive` of `wf_transport` into `rx_frame`; each read is one frame"
    )
    # With counters per message the link calls the function behind `_dispatch_frame`.
    dispatcher = f"`{prefix}_dispatch_{'counted' if interface.message_counters else 'frame'}`"
    receives = any(way != "send" for way in ways.values())
    delivered = (
        ("DispatchesEveryMessage",) if receives else ("NotForThisUnit", "RejectsUnknownMessageId")
    )
    rows: list[Sequence[object]] = [
        (
            "Transport (user)",
            f"`{prefix}_link`",
            "received bytes",
            into,
            verified("DeliversByteByByte", *delivered),
        ),
        (
            "`wf_link`",
            dispatcher,
            "frame bytes and size",
            f"call of `{prefix}_dispatch` on the same thread",
            verified(*delivered),
        ),
    ]
    if receives:
        rows += [
            (
                dispatcher,
                f"`{prefix}_handler` (user)",
                "decoded message (on the stack)",
                "callback `on_<Message>_received`",
                verified("DispatchesEveryMessage"),
            ),
            (
                dispatcher,
                f"`{prefix}_handler` (user)",
                "raw payload and frame (valid during the call)",
                "callback `on_<Message>_raw`",
                verified("DeliversRawBytesWithoutDecoding", "RawCanForwardToDecoder"),
            ),
        ]
    rows.append(
        (
            dispatcher,
            f"`{prefix}_handler` (user)",
            UNHANDLED,
            "callback `on_unhandled`",
            verified(
                "RejectsUnknownMessageId",
                "NotForThisUnit",
                *(f"RawDecodeErrorOf{name}" for name in ways),
            ),
        )
    )
    sent = _sent(ctx, interface)
    if sent:
        encodes = llr.display_id(f"{interface.name}.FRAME_ENCODE", ctx.project.llr_ids)
        golden = {
            entry.id
            for entry in ctx.tests
            if entry.id.startswith("Golden.") and encodes in entry.verifies
        }
        examples = sorted(golden)[:3]
        rows += [
            (
                "User",
                ", ".join(f"`{prefix}_encode_{name}`" for name in sent),
                "message value",
                "call, also through `_link_send_<Message>`",
                verified("EncodeFrameNeedsRoom", extra=examples),
            ),
            (
                f"`{prefix}_link`",
                "Transport (user)",
                "frame bytes",
                "`send` of `wf_transport`",
                verified("SendsThroughTheLink", extra=examples),
            ),
        ]
    return rows


def control_coupling(ctx: DocsContext) -> list[str]:
    """Return the control coupling section and the assumptions, for the interfaces there are."""
    interfaces = ctx.project.interfaces.values()
    lines = [
        (
            "Receiving: the `_link_poll` function of an interface calls `wf_link_poll`, which "
            "calls `receive` of the `wf_transport`. For each frame the link calls the dispatcher "
            "of the interface, which calls the callbacks of the handler."
        ),
        "",
    ]
    framed = sorted(item.name for item in interfaces if item.framing.kind != "none")
    unframed = sorted(item.name for item in interfaces if item.framing.kind == "none")
    if framed:
        lines += [
            (
                f"With framing ({', '.join(framed)}): the received bytes go into a ring, and "
                "`wf_frame_decoder` takes complete frames from it."
            ),
            "",
        ]
    if unframed:
        lines += [
            (
                f"Without framing ({', '.join(unframed)}): each read of the transport is one "
                "frame, given to the dispatcher directly; ring and frame decoder are not used."
            ),
            "",
        ]
    senders = sorted(item.name for item in interfaces if _sent(ctx, item))
    if senders:
        lines += [
            (
                f"Sending ({', '.join(senders)}): `_link_send_<Message>` calls "
                "`_encode_<Message>`, which writes the frame, and hands the frame to `send` of "
                "the transport."
            ),
            "",
        ]
    return [
        *lines,
        "`_link_send_frame` hands a frame the application already has to `send` of the transport.",
        "",
        "## Assumptions",
        "",
        "- A link is used by one thread at a time; the C runtime has no locks.",
        "- The raw bytes given to `on_<Message>_raw` are valid only during the call.",
        "- The generated codec is reentrant: it keeps no state outside the objects it is given.",
        "",
    ]
