---
title: "How to design a binary protocol for a serial (UART) link"
description: "Frame a UART byte stream with sync, length, id, payload and CRC, recover after errors without losing good frames, and test it with a C receiver."
---

# How to design a binary protocol for a serial (UART) link

Send every message as a frame: a fixed sync pattern, a length, a message id, the payload and a CRC. The receiver looks
for the sync pattern, checks the length against a maximum, waits for that many bytes and accepts the frame only when
the CRC matches. When a check fails it skips one byte and searches again, so that one damaged frame does not cost its
neighbours.

## Why does a UART need a protocol at all?
A UART delivers bytes. A 14-byte message can arrive as 5 bytes and then 9, or joined to the next one.

The frame has to carry what the wire does not:

| Part | What it is for | What goes wrong without it |
|---|---|---|
| Sync | marks where a frame may start | a receiver that joins late has to try every byte as a start |
| Length | says where the frame ends | the size must be known from the id, and unknown messages cannot be skipped |
| Message id | says how to read the payload | a second message type cannot be added later |
| Payload | the data | |
| Check (CRC) | tells a good frame from a damaged or false one | noise is accepted as data |

This page uses one example, a sensor reading of 8 bytes. All numbers are little-endian (low byte first):

| Bytes | Field | Value |
|---|---|---|
| `AA 55` | sync, 0x55AA | constant |
| `08` | length | 8 payload bytes |
| `01` | message id | 1, Reading |
| `03` | node | 3 |
| `40 E2 01 00` | time_ms | 123456 |
| `66 08` | temperature | 2150, in 0.01 degC, so 21.50 degC |
| `01` | status | 1 |
| `C7 6B` | CRC-16, 0x6BC7 | over the 12 bytes before it |

The length counts the payload only here; other protocols include the CRC or the whole frame.

## How does a receiver find the start of a frame?
By searching for the sync pattern, but `AA 55` can also occur inside a payload: a `time_ms` of 21930 is sent as
`AA 55 00 00`. A receiver that is switched on in the middle of that frame finds a false start, which only length check
and CRC can reject.

What the receiver does after an error decides how much is lost. Suppose the link also has a text message, id 2, with 1
to 26 bytes. Take four frames: A, C and D are readings, B is an 8-byte text. One bit flips in the length of B: `08`
becomes `0C`, also valid for a text. The receiver now waits for 18 bytes, so it takes the 14 bytes of B and the first
4 of C. The CRC does not match. Then either:

- **Drop everything received so far.** The first 4 bytes of C go too. The rest of C has no sync pattern, so C is lost.
- **Skip one byte and rescan.** Only the first `AA` of B goes. The receiver searches the 17 bytes that it still has,
  finds the start of C and delivers it when the rest arrives.

So keep the bytes of a frame until the CRC is checked. A state machine that forgets each byte behaves like the first
case.

## What does a complete receiver look like in C?
This one scans a small buffer. Save it as `serial_rx.h`:

```c
#ifndef SERIAL_RX_H
#define SERIAL_RX_H
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

enum { HEADER_SIZE = 4, CRC_SIZE = 2, MAX_PAYLOAD = 26, MAX_FRAME = HEADER_SIZE + MAX_PAYLOAD + CRC_SIZE };

/* payload points into the receiver's buffer: it is valid only during the call. */
typedef void (*frame_fn)(uint8_t id, const uint8_t *payload, size_t size);

/* Start with every member zero: receiver rx = {0}; */
typedef struct {
    uint8_t buf[MAX_FRAME];
    size_t used;
    bool drop_all;            /* wrong on purpose, for the comparison below; leave it false */
    unsigned long skipped, bad_length, bad_crc;
} receiver;

/* The lengths that a message id allows. Add a case for every message. */
static inline bool length_ok(uint8_t id, size_t length) {
    switch (id) {
    case 0x01U: return length == 8U;         /* Reading */
    case 0x02U: return length >= 1U;         /* Text, 1 to MAX_PAYLOAD bytes */
    default:    return true;                 /* unknown id: the CRC decides */
    }
}

/* Poly 0x1021, init 0xFFFF, not reflected, no final XOR: "123456789" gives 0x29B1. */
static inline uint16_t crc16(const uint8_t *data, size_t size) {
    uint16_t crc = 0xFFFFU;
    for (size_t i = 0; i < size; i++) {
        crc = (uint16_t)(crc ^ ((unsigned)data[i] << 8));
        for (int bit = 0; bit < 8; bit++) {
            const unsigned shifted = (unsigned)crc << 1;
            crc = (uint16_t)((crc & 0x8000U) != 0U ? shifted ^ 0x1021U : shifted);
        }
    }
    return crc;
}

static inline void rx_drop(receiver *rx, size_t count) {
    rx->used -= count;
    memmove(rx->buf, rx->buf + count, rx->used);
}

/* Delivers every complete frame in the buffer; returns when it needs more bytes. */
static inline void rx_scan(receiver *rx, frame_fn on_frame) {
    while (rx->used > 0U) {
        const uint8_t *b = rx->buf;
        if (b[0] != 0xAAU || (rx->used > 1U && b[1] != 0x55U)) {
            rx->skipped++;
            rx_drop(rx, 1U);
            continue;
        }
        if (rx->used < HEADER_SIZE) {
            return;
        }
        const size_t length = b[2];
        if (length > MAX_PAYLOAD || !length_ok(b[3], length)) { /* checked before it is used */
            rx->bad_length++;
            rx_drop(rx, rx->drop_all ? rx->used : 1U);
            continue;
        }
        const size_t covered = HEADER_SIZE + length;
        if (rx->used < covered + CRC_SIZE) {
            return;
        }
        const uint16_t received = (uint16_t)(b[covered] | ((unsigned)b[covered + 1U] << 8));
        if (received != crc16(b, covered)) {
            rx->bad_crc++;
            rx_drop(rx, rx->drop_all ? rx->used : 1U);
            continue;
        }
        on_frame(b[3], b + HEADER_SIZE, length);
        rx_drop(rx, covered + CRC_SIZE);
    }
}

/* rx_byte and rx_idle must not interrupt each other or be called from on_frame. */

/* Call for every received byte. The buffer cannot overflow: rx_scan never leaves a full one. */
static inline void rx_byte(receiver *rx, uint8_t byte, frame_fn on_frame) {
    rx->buf[rx->used++] = byte;
    rx_scan(rx, on_frame);
}

/* Call when the line has been quiet for longer than a sender ever pauses inside a frame. */
static inline void rx_idle(receiver *rx, frame_fn on_frame) {
    while (rx->used > 0U) {
        rx->skipped++;
        rx_drop(rx, 1U);                     /* the frame at the front will never be completed */
        rx_scan(rx, on_frame);               /* but a whole one may be waiting behind it */
    }
}
#endif
```

The length is checked twice before anything uses it. `MAX_PAYLOAD` keeps the receiver from writing past the buffer.
`length_ok()` rejects a length that does not fit the message id; in the callback it would be too late, because a good
frame that starts inside the false one is already lost.

`demo.c` sends the four frames through it, once with each policy:

```c
#include "serial_rx.h"
#include <stdio.h>

static void print_frame(uint8_t id, const uint8_t *p, size_t size) {
    if (id != 0x01U) {
        return;                              /* only Reading is printed */
    }
    const unsigned long time_ms = p[1] | ((unsigned long)p[2] << 8) | ((unsigned long)p[3] << 16) |
                                  ((unsigned long)p[4] << 24);
    printf("  frame id=%u size=%u time_ms=%lu\n", (unsigned)id, (unsigned)size, time_ms);
}

int main(void) {
    static const uint8_t stream[] = {
        0xAA, 0x55, 0x08, 0x01, 0x03, 0x40, 0xE2, 0x01, 0x00, 0x66, 0x08, 0x01, 0xC7, 0x6B, /* A */
        0xAA, 0x55, 0x0C, 0x02, 0x53, 0x45, 0x4C, 0x46, 0x54, 0x45, 0x53, 0x54, 0x3E, 0x5B, /* B: 08 -> 0C */
        0xAA, 0x55, 0x08, 0x01, 0x03, 0x08, 0xE3, 0x01, 0x00, 0x66, 0x08, 0x01, 0x26, 0x60, /* C */
        0xAA, 0x55, 0x08, 0x01, 0x03, 0x6C, 0xE3, 0x01, 0x00, 0x66, 0x08, 0x01, 0xFA, 0x12, /* D */
    };
    for (int run = 0; run < 2; run++) {
        receiver rx = {.drop_all = run == 0};
        puts(rx.drop_all ? "drop everything:" : "skip one byte and rescan:");
        for (size_t i = 0; i < sizeof stream; i++) {
            rx_byte(&rx, stream[i], print_frame);
        }
        printf("  skipped=%lu bad_length=%lu bad_crc=%lu\n", rx.skipped, rx.bad_length, rx.bad_crc);
    }
    return 0;
}
```

```sh
gcc -std=c99 -Wall -Wextra -Wconversion -Werror demo.c -o demo && ./demo
```
```text
drop everything:
  frame id=1 size=8 time_ms=123456
  frame id=1 size=8 time_ms=123756
  skipped=10 bad_length=0 bad_crc=1
skip one byte and rescan:
  frame id=1 size=8 time_ms=123456
  frame id=1 size=8 time_ms=123656
  frame id=1 size=8 time_ms=123756
  skipped=13 bad_length=0 bad_crc=1
```

The first run loses the good frame C (123656). A receiver that empties a whole DMA buffer on an error would lose D as
well. With `drop_all` false, the receiver gave these results in a test:

| Input | Frames delivered | What happened |
|---|---|---|
| one good frame | 1 | |
| `00 FF AA AA 13`, then a good frame | 1 | 5 bytes skipped |
| a frame with `AA 55` inside the payload | 1 | accepted whole; the payload is never searched |
| the same frame joined at the inner `AA 55`, then a good frame | 1 | the false start fails the CRC |
| length `08` changed to `FF`, then a good frame | 1 | rejected by the length limit |
| reading, length `08` changed to `0C`, then a good frame | 1 | rejected by `length_ok()` |
| text, length `08` changed to `0C`, then a good frame | 1 | rejected by the CRC |
| one CRC bit changed, then a good frame | 1 | rejected by the CRC |

## Why does the receiver need a timeout?
A frame split in two reads works by design, since the receiver takes one byte at a time. Change the length of the text
from `08` to `1A` (26) and it waits for 32 bytes. If one good frame follows and the line goes quiet, it is stuck
behind the damaged one. In the test only `rx_idle()` delivered it.

Call `rx_idle()` when no byte has arrived for longer than a sender ever pauses inside a frame. At 115200 baud with 8N1
a byte takes about 87 microseconds and a 32-byte frame about 2.8 ms. USB serial adapters and operating systems deliver
bytes in bursts, so measure the gaps before you choose the limit.

## When are COBS or SLIP the better choice?
Both change the data so that one byte value never occurs in it. That value marks the end of a frame, so no length is
needed, and a lost receiver waits for the next one.

- **SLIP** ([RFC 1055](https://www.rfc-editor.org/rfc/rfc1055.txt)) ends a frame with `C0` and replaces `C0` and `DB`
  in the data by two bytes each. A payload full of those values doubles in size.
- **COBS** ([description](https://en.wikipedia.org/wiki/Consistent_Overhead_Byte_Stuffing)) removes all zero bytes and
  ends a frame with `00`. It costs at most one byte for each 254 bytes of data (at least one), plus the `00`. The
  payload above, `03 40 E2 01 00 66 08 01`, becomes `05 03 40 E2 01 04 66 08 01 00`.

Choose one of them, usually COBS, when you own both ends and want the simplest recovery. Choose sync and length when
the interface is already defined that way. COBS and SLIP detect no errors, so keep the CRC.

## Which CRC should a serial protocol use?
A 16-bit CRC is a common choice for short frames. Random garbage passes it about once in 65536 tries. For the 14-byte
frame above we checked every combination: as long as the CRC is checked at the original length, all errors of 1, 2 or
3 flipped bits are detected and 390 of the 6.2 million combinations of 4 bits are not, but a single flipped bit in the
length byte can break that condition. If an undetected error is dangerous, choose the polynomial from the frame length
and the number of bit errors it must detect. The [FAA report on CRCs and
checksums](https://www.faa.gov/sites/faa.gov/files/aircraft/air_cert/design_approvals/air_software/TC-14-49.pdf)
explains how, and covers the length problem too. For example, `AA 55 08 01 02 A3 84 F9 00 66 08 01 F7 03` with its
length changed to `00` has a matching CRC as an empty frame. `length_ok()` rejects that one, but it cannot protect a
message of variable length in the same way.

### Why do two sides compute different CRCs?
Because "CRC-16 CCITT" names a polynomial (0x1021), not an algorithm. The initial value, the bit order (reflected or
not) and the final XOR differ too. Run both sides on the ASCII string `123456789` and look up the result:

| Result | Initial value | Reflected | Final XOR | Name in the RevEng catalogue |
|---|---|---|---|---|
| 0x29B1 | 0xFFFF | no | 0x0000 | CRC-16/IBM-3740 (also CCITT-FALSE) |
| 0x31C3 | 0x0000 | no | 0x0000 | CRC-16/XMODEM |
| 0xE5CC | 0x1D0F | no | 0x0000 | CRC-16/SPI-FUJITSU |
| 0xD64E | 0xFFFF | no | 0xFFFF | CRC-16/GENIBUS |
| 0xCE3C | 0x0000 | no | 0xFFFF | CRC-16/GSM |
| 0x2189 | 0x0000 | yes | 0x0000 | CRC-16/KERMIT (also CCITT) |
| 0x6F91 | 0xFFFF | yes | 0x0000 | CRC-16/MCRF4XX |
| 0x906E | 0xFFFF | yes | 0xFFFF | CRC-16/IBM-SDLC (also X-25) |

We computed all eight and checked them against the [RevEng
catalogue](https://reveng.sourceforge.io/crc-catalogue/16.htm).

If that agrees and real frames still fail, compare:

- **Coverage.** For the example frame the CRC is 0x6BC7 over header and payload, 0x4FA2 without the sync bytes and
  0x3ECD over the payload only. Cover the length and the id as well as the payload.
- **Byte order.** 0x6BC7 is sent here as `C7 6B`. A receiver that expects the high byte first sees 0xC76B.

## How should the fields be defined?
- **Byte order:** state it once for the whole protocol. Do not copy a struct with `memcpy`: [padding and byte order
  change the bytes](serialize-c-struct.md).
- **Width:** use fixed widths (`uint32_t`, not `int` or `long`).
- **Units and scaling:** put the unit in the definition. An `i16` in 0.01 degC covers -327.68 to 327.67 degC without
  floating point. State the valid range too.
- **Wrap-around:** a `u32` in milliseconds overflows after 49.7 days.
- **Reserved bits:** the sender writes 0 and the receiver ignores them. Otherwise they cannot be used later without
  updating every receiver.

## What happens when a field is added later?
An old receiver sees length 9 where it knows 8. Decide now what it does: if it reads the 8 bytes that it knows and
ignores the rest, fields can be appended at the end. If it rejects the frame, as `length_ok()` does here, both sides
must be updated together.

Never insert, reorder or resize a field under one id: give the new layout a new id, and let receivers skip ids that
they do not know. Send a protocol version at start-up so that a mismatch is reported.

## How can the definition stay the same as the code?
By generating the code from the definition. WireForge generates C99 or C++17 code from a YAML file; the other side
does not need it. This is the frame of this page with its Reading message, saved as `sensor_node/project.yaml`:

```yaml
schema_version: 1
project: sensor_node
version: "1.0.0"
namespace: sensor_node
defaults: { endian: little }

checksums:
  crc16: { algo: crc, width: 16, poly: 0x1021, init: 0xFFFF, refin: false, refout: false, xorout: 0, check: 0x29B1 }

messages:
  Reading:
    id: 0x01
    fields:
      - { name: node, type: u8, min: 1, max: 32, default: 1 }
      - { name: time_ms, type: u32, units: ms }
      - { name: temperature, type: i16, min: -4000, max: 12500, units: cdegC }
      - { name: status, type: u8 }

interfaces:
  uart:
    version: "1.0.0"
    direction: both
    header:
      fields:
        - { name: sync, type: u16, const: 0x55AA, role: sync }
        - { name: length, type: u8, role: payload_length }
        - { name: msg_id, type: u8, role: message_id }
    trailer:
      fields:
        - { name: crc, type: u16, checksum: { use: crc16, covers: { scope: header_and_payload } } }
    framing: { kind: sync_length, max_frame_size: 32, resync: true }
    messages: [Reading]
```

```sh
wireforge validate sensor_node
wireforge encode sensor_node Reading '{ node: 3, time_ms: 123456, temperature: 2150, status: 1 }' --interface uart
wireforge decode sensor_node aa5508010340e20100670801c76b --interface uart
```
```text
sensor_node: OK
aa5508010340e20100660801c76b
ChecksumMismatch at /trailer/crc: received 27591, computed 23799
```

`encode` gives the frame from the start of this page. `decode` got it with one bit changed (`66` to `67`). Then:

```sh
wireforge generate sensor_node -o out --language c
wireforge test sensor_node -o build --language c
wireforge wireshark sensor_node -o sensor_node.lua
```

This writes C files with the struct, range checks, encoder, decoder, framing and CRC, runs the generated tests (36
passed) and writes a [Wireshark dissector](wireshark-custom-protocol.md).

With `resync: true` the generated receiver skips one byte and rescans: on the stream of `demo.c` it delivered A, C and
D.

Limits: the framing kinds are `none`, `fixed`, `sync_length` and `length_prefixed`
([schema](../SCHEMA_SPEC.md#10-interfaces)), so there is no COBS or SLIP. The receiver has no timer; a timeout stays in
your code. Its frame search checks the length against the maximum frame size and, with `resync: true` and a checksum
over header and payload as here, against the sizes the message id can have. A field appended to a message counts as a
breaking change unless the interface sets `allow_trailing_bytes: true`. WireForge is free for development, evaluation
and CI; production use needs a commercial license. The generated code and its runtime are MIT. Next: [your own
protocol](../tutorial/03_your_own_protocol.md), and [when another tool fits better](../COMPARISON.md).

## Checklist for a serial protocol specification
```text
Framing
[ ] Sync pattern given as bytes in the order they are sent
[ ] Length: width, what it counts, largest allowed value
[ ] Message ids listed, and what a receiver does with an unknown id
[ ] Receiver checks the length against the maximum and the message id before using it
[ ] Receiver skips one byte and rescans after a bad length or CRC
[ ] Timeout for an incomplete frame, in milliseconds
CRC
[ ] Width, polynomial, initial value, reflection, final XOR
[ ] Result for the ASCII string 123456789
[ ] First and last byte covered
[ ] Byte order of the CRC on the wire
Fields
[ ] Byte order for the whole protocol
[ ] Width, signedness, unit, scale and valid range of every field
[ ] Reserved bits: sent as 0, ignored on receipt
[ ] Rule for appended fields, and how the version is reported
Tests
[ ] One complete example frame in hex, with the value of every field
[ ] Garbage before a frame, sync bytes in a payload, a frame split in two reads
[ ] Damaged length and damaged CRC, each followed by a good frame that must arrive
```
