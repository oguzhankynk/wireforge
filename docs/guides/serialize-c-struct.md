---
title: "How to serialize a C struct to bytes, and why memcpy is not enough"
description: "Marshal and unmarshal a C struct field by field with shifts, in portable C99. See what memcpy sends: padding, host byte order and leaked memory."
---

# How to serialize a C struct to bytes, and why memcpy is not enough

Write each field into a byte buffer yourself, in a fixed order, with shifts that set the byte order, and read it back the
same way. Turning a struct into bytes is called serialization or marshalling; the way back is deserialization or
unmarshalling. `memcpy` of the whole struct copies the compiler's memory layout instead, including its padding and the
CPU's byte order. To marshal a struct is to produce the bytes your protocol defines, whatever the compiler did in memory.

The example is one measurement of a sensor node. The struct, `reading.h`:

```c
#ifndef READING_H
#define READING_H
#include <stdint.h>

struct reading {
    uint8_t node;         /* 1..32 */
    uint32_t time_ms;
    int16_t temperature;  /* 0.01 degC, -4000..12500 */
    uint8_t status;
};

#endif
```

The protocol says: the four fields in this order, no gaps, little-endian. That is 1 + 4 + 2 + 1 = 8 bytes.

## What does memcpy of a struct really send?

This program copies the struct into a buffer. The memory of the message held something else before, as a reused buffer or
a stack slot does in a real program. This is `copy.c`:

```c
#include <stdio.h>
#include <string.h>
#include "reading.h"

int main(void)
{
    /* A message buffer that held a secret before it was reused. */
    static union { char text[12]; struct reading msg; } slot = { "secret-token" };
    uint8_t buf[sizeof slot.msg];

    slot.msg.node = 3;
    slot.msg.time_ms = 123456;
    slot.msg.temperature = 2150;
    slot.msg.status = 1;
    memcpy(buf, &slot.msg, sizeof slot.msg);

    for (size_t i = 0; i < sizeof buf; i++) {
        printf("%02X ", (unsigned)buf[i]);
    }
    printf("(%zu bytes)\n", sizeof buf);
    return 0;
}
```

```sh
gcc -std=c99 -Wall -Wextra -Wconversion -Werror copy.c -o copy && ./copy
```

With GCC 13 on x86-64 it prints 12 bytes, not 8:

```text
03 65 63 72 40 E2 01 00 66 08 01 6E (12 bytes)
```

| | node | gap | time_ms | temperature | status | gap |
|---|---|---|---|---|---|---|
| `memcpy` | `03` | `65 63 72` | `40 E2 01 00` | `66 08` | `01` | `6E` |
| protocol | `03` | | `40 E2 01 00` | `66 08` | `01` | |

## Which traps does the struct layout hide?

### Padding, and what leaks through it

The compiler puts three bytes after `node` so that `time_ms` is aligned, and one at the end so that arrays of the struct
stay aligned. In the output those bytes are `65 63 72` and `6E`: "ecr" and "n", pieces of the old secret. Clearing the
struct with `memset` first helps in practice, but C lets padding take unspecified values when a member is stored, and
[CERT DCL39-C](https://cmu-sei.github.io/secure-coding-standards/sei-cert-c-coding-standard/rules/declarations-and-initialization-dcl/dcl39-c)
does not accept it as a fix for that reason.

### Byte order

The same `copy.c`, built with `powerpc-linux-gnu-gcc -static` and run under `qemu-ppc` (32-bit PowerPC, big-endian):

```text
03 65 63 72 00 01 E2 40 08 66 01 6E (12 bytes)
```

`time_ms` and `temperature` are reversed. Two boards that both use `memcpy` agree only while their CPUs and compilers do.

### Packed structs

`#pragma pack(1)` or `__attribute__((packed))` removes the padding. With the attribute added to the struct, the same copy
gives these bytes on x86-64 and on PowerPC:

```text
03 40 E2 01 00 66 08 01 (8 bytes)
03 00 01 E2 40 08 66 01 (8 bytes)
```

The first line matches the protocol, which is why packing looks like the answer. The second shows that it fixes padding
only. It is also a compiler extension, and it leaves `time_ms` at an odd address. The compiler handles that when you write
`msg.time_ms`, but not once you take a pointer to the member, as in `member.c`:

```c
#include <stdint.h>

struct __attribute__((packed)) reading_packed {
    uint8_t node;
    uint32_t time_ms;
    int16_t temperature;
    uint8_t status;
};

uint32_t *time_field(struct reading_packed *msg)
{
    return &msg->time_ms;
}
```

```text
member.c:12:12: warning: taking address of packed member of 'struct reading_packed' may result in an unaligned pointer value [-Waddress-of-packed-member]
```

### Casting the receive buffer to a struct pointer

This is the same shortcut in the other direction, `cast.c`:

```c
#include <stdio.h>
#include "reading.h"

int main(void)
{
    /* One stray byte, then the frame AA 55 08 01 <payload> C7 6B, then unused space. */
    static const uint8_t rx[32] = { 0x00, 0xAA, 0x55, 0x08, 0x01,
                                    0x03, 0x40, 0xE2, 0x01, 0x00, 0x66, 0x08, 0x01, 0xC7, 0x6B };
    const struct reading *msg = (const struct reading *)&rx[5];

    printf("time_ms %lu\n", (unsigned long)msg->time_ms);
    return 0;
}
```

It compiles without a warning under `-Wall -Wextra` and prints `time_ms 17327616` instead of 123456, because the struct
has padding and the payload does not. GCC's `-Wcast-align=strict` does warn about the cast. Built with
`-fsanitize=undefined` the program also reports:

```text
cast.c:11:47: runtime error: member access within misaligned address 0x561b4d5de045 for type 'const struct reading', which requires 4 byte alignment
```

The access is not the only fault: converting to a pointer that is misaligned for its type is already undefined (C99
6.3.2.3p7). A packed struct would cure the padding and the alignment, but not the byte order. There is a second problem:
the buffer is an array of `uint8_t`, and reading it as a `struct reading` breaks the aliasing rules, so the optimizer may
assume it never happens. CERT covers both, in
[EXP36-C](https://cmu-sei.github.io/secure-coding-standards/sei-cert-c-coding-standard/rules/expressions-exp/exp36-c)
(alignment) and
[EXP39-C](https://cmu-sei.github.io/secure-coding-standards/sei-cert-c-coding-standard/rules/expressions-exp/exp39-c)
(aliasing).

### Bit-fields

This is `bits.c`:

```c
#include <stdio.h>
#include <string.h>

struct flags {
    unsigned int mode : 3;
    unsigned int armed : 1;
    unsigned int channel : 4;
};

int main(void)
{
    struct flags f = { 5, 1, 2 };
    unsigned char b[sizeof f];

    memcpy(b, &f, sizeof f);
    printf("first byte %02X, sizeof %zu\n", (unsigned)b[0], sizeof f);
    return 0;
}
```

```text
first byte 2D, sizeof 4     (x86-64)
first byte B2, sizeof 4     (PowerPC)
```

One compiler family, two layouts. The order of bit-fields in their storage unit, and whether they may cross its boundary,
are implementation-defined;
[CERT EXP11-C](https://cmu-sei.github.io/secure-coding-standards/sei-cert-c-coding-standard/recommendations/expressions-exp/exp11-c)
says not to rely on them. On the wire, use a plain byte with shifts, and masks so that a value that is too large cannot
change its neighbour. With `unsigned int` variables and a `uint8_t b`:

```c
b = (uint8_t)((mode & 7U) | ((armed & 1U) << 3) | ((channel & 15U) << 4));  /* write */

mode = b & 7U;                                                              /* read */
armed = (b >> 3) & 1U;
channel = (b >> 4) & 15U;
```

### Floats, bool and enum values

Received bytes can hold values that your code never wrote. This is `values.c`:

```c
#include <math.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>

enum mode { MODE_IDLE, MODE_ACTIVE };

int main(void)
{
    const unsigned char wire_bool = 2, wire_mode = 7;
    const float speed = NAN;
    const enum mode mode = (enum mode)wire_mode;
    bool armed;

    printf("NaN rejected by (x < 0 || x > 100): %d\n", speed < 0.0F || speed > 100.0F);
    printf("NaN rejected by !(x >= 0 && x <= 100): %d\n", !(speed >= 0.0F && speed <= 100.0F));
    printf("mode 7 is %s\n", mode == MODE_IDLE ? "idle" : "active");
    memcpy(&armed, &wire_bool, sizeof armed);
    printf("bool 2 is %s\n", armed ? "true" : "false");
    return 0;
}
```

```text
NaN rejected by (x < 0 || x > 100): 0
NaN rejected by !(x >= 0 && x <= 100): 1
mode 7 is active
bool 2 is true
```

That is GCC 13 on x86-64.

- **Float:** copy it to a `uint32_t` with `memcpy` and send that integer with shifts (both ends must use IEEE 754). On
  receipt, write the range check so that NaN fails it.
- **Enum:** 7 is not a member, yet the code calls it active. Compare the integer with the known members before converting.
- **Bool:** built with Clang 18, the same program prints `bool 2 is false`. The behavior is undefined, so either answer is
  allowed, and `-fsanitize=undefined` reports it. Read a `uint8_t`, accept 0 and 1, and refuse the rest.

### int, long and size_t

Printing `sizeof(int)`, `sizeof(long)` and `sizeof(size_t)` gives:

```text
int 4, long 8, size_t 8     (x86-64)
int 4, long 4, size_t 4     (32-bit PowerPC)
```

A struct with a `long` or a `size_t` changes size between targets. Use the `<stdint.h>` types for anything that is sent.

## Marshal and unmarshal by hand

The interface, `marshal.h`:

```c
#ifndef MARSHAL_H
#define MARSHAL_H
#include <stddef.h>
#include "reading.h"

#define READING_WIRE_SIZE ((size_t)8)

typedef enum { READING_OK, READING_BAD_SIZE, READING_BAD_VALUE } reading_status;

/* Writes READING_WIRE_SIZE bytes to buf, or nothing on error. */
reading_status reading_marshal(const struct reading *msg, uint8_t *buf, size_t capacity);
/* Fills *msg from exactly READING_WIRE_SIZE bytes, or leaves it unchanged on error. */
reading_status reading_unmarshal(const uint8_t *buf, size_t size, struct reading *msg);

#endif
```

And the code, `marshal.c`. It never looks at how the struct or the CPU stores a number, so it needs no `#ifdef` for byte
order and no `htonl`, and it allocates nothing:

```c
#include "marshal.h"

static void put_u16le(uint8_t *p, uint16_t v)
{
    p[0] = (uint8_t)(v & 0xFFU);
    p[1] = (uint8_t)(v >> 8);
}

static void put_u32le(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)(v & 0xFFU);
    p[1] = (uint8_t)((v >> 8) & 0xFFU);
    p[2] = (uint8_t)((v >> 16) & 0xFFU);
    p[3] = (uint8_t)(v >> 24);
}

static uint16_t get_u16le(const uint8_t *p)
{
    return (uint16_t)(p[0] | ((unsigned)p[1] << 8));
}

static uint32_t get_u32le(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static int16_t get_i16le(const uint8_t *p)
{
    int32_t v = get_u16le(p);
    return (int16_t)(v > INT16_MAX ? v - 65536 : v);  /* always in range, so the cast is exact */
}

static int in_range(const struct reading *msg)
{
    return msg->node >= 1 && msg->node <= 32
        && msg->temperature >= -4000 && msg->temperature <= 12500;
}

reading_status reading_marshal(const struct reading *msg, uint8_t *buf, size_t capacity)
{
    if (capacity < READING_WIRE_SIZE) {
        return READING_BAD_SIZE;
    }
    if (!in_range(msg)) {
        return READING_BAD_VALUE;
    }
    buf[0] = msg->node;
    put_u32le(&buf[1], msg->time_ms);
    put_u16le(&buf[5], (uint16_t)msg->temperature);  /* modulo 65536, defined by C */
    buf[7] = msg->status;
    return READING_OK;
}

reading_status reading_unmarshal(const uint8_t *buf, size_t size, struct reading *msg)
{
    struct reading in;

    if (size != READING_WIRE_SIZE) {
        return READING_BAD_SIZE;
    }
    in.node = buf[0];
    in.time_ms = get_u32le(&buf[1]);
    in.temperature = get_i16le(&buf[5]);
    in.status = buf[7];
    if (!in_range(&in)) {
        return READING_BAD_VALUE;
    }
    *msg = in;
    return READING_OK;
}
```

Three details matter:

- `(uint32_t)p[3] << 24` has the cast because `p[3]` is promoted to `int`, and shifting a 1 into its sign bit is undefined.
- Converting a `uint16_t` above 32767 to `int16_t` is implementation-defined in C99. `get_i16le` subtracts 65536 first.
- `reading_unmarshal` checks the size before it reads, and the ranges before it touches the caller's struct.

## How do you test it?

With a round trip, fixed bytes and input that must be refused. This is `test.c`:

```c
#include <stdio.h>
#include <string.h>
#include "marshal.h"

static int failures;

static void check(int ok, const char *what)
{
    printf("%s %s\n", ok ? "ok  " : "FAIL", what);
    failures += !ok;
}

int main(void)
{
    static const uint8_t warm[8] = { 0x03, 0x40, 0xE2, 0x01, 0x00, 0x66, 0x08, 0x01 };
    static const uint8_t cold[8] = { 0x03, 0x40, 0xE2, 0x01, 0x00, 0x2E, 0xFB, 0x01 };
    static const uint8_t bad_node[8] = { 0x21, 0x40, 0xE2, 0x01, 0x00, 0x66, 0x08, 0x01 };
    static const uint8_t hot[8] = { 0x03, 0x40, 0xE2, 0x01, 0x00, 0xD5, 0x30, 0x01 };
    struct reading msg = { 3, 123456, 2150, 1 };
    struct reading out = { 0, 0, 0, 0 };
    uint8_t buf[READING_WIRE_SIZE];
    int same = 1;

    for (int t = -4000; t <= 12500; t++) {
        msg.temperature = (int16_t)t;
        same = same && reading_marshal(&msg, buf, sizeof buf) == READING_OK
            && reading_unmarshal(buf, sizeof buf, &out) == READING_OK
            && out.node == 3 && out.time_ms == 123456 && out.temperature == t && out.status == 1;
    }
    check(same, "round trip, every temperature");

    msg.temperature = 2150;
    check(reading_marshal(&msg, buf, sizeof buf) == READING_OK && memcmp(buf, warm, 8) == 0,
          "marshal gives the bytes of the specification");
    check(reading_unmarshal(cold, sizeof cold, &out) == READING_OK
              && out.time_ms == 123456 && out.temperature == -1234,
          "unmarshal reads -12.34 degC");
    check(reading_unmarshal(warm, 7, &out) == READING_BAD_SIZE, "7 bytes are refused");
    check(reading_unmarshal(bad_node, 8, &out) == READING_BAD_VALUE, "node 33 is refused");
    check(reading_unmarshal(hot, 8, &out) == READING_BAD_VALUE, "125.01 degC is refused");
    check(out.node == 3 && out.temperature == -1234, "refused input leaves the message unchanged");

    check(reading_marshal(&msg, buf, 7) == READING_BAD_SIZE, "a 7-byte buffer is refused");
    msg.temperature = 12501;
    check(reading_marshal(&msg, buf, sizeof buf) == READING_BAD_VALUE && memcmp(buf, warm, 8) == 0,
          "marshal refuses 125.01 degC and writes nothing");
    return failures != 0;
}
```

```sh
gcc -std=c99 -Wall -Wextra -Wconversion -Werror marshal.c test.c -o test && ./test
```

```text
ok   round trip, every temperature
ok   marshal gives the bytes of the specification
ok   unmarshal reads -12.34 degC
ok   7 bytes are refused
ok   node 33 is refused
ok   125.01 degC is refused
ok   refused input leaves the message unchanged
ok   a 7-byte buffer is refused
ok   marshal refuses 125.01 degC and writes nothing
```

The PowerPC build passes the same nine checks. A round trip alone does not prove the format, because a mistake made in both
directions cancels out. With `time_ms` byte-swapped in both functions on purpose, the first three lines become:

```text
ok   round trip, every temperature
FAIL marshal gives the bytes of the specification
FAIL unmarshal reads -12.34 degC
```

Take the fixed bytes from the specification or a capture of the real device, not from your own encoder.

## Should you use Protocol Buffers, nanopb, FlatBuffers or CBOR instead?

Yes, if both ends are yours and you may choose the format. You get maintained libraries and a way to add fields later:

- [Protocol Buffers](https://protobuf.dev/programming-guides/encoding/) puts a tag with the field number and type before
  each value, so an old parser can skip fields it does not know.
- [nanopb](https://jpa.kapsi.fi/nanopb/docs/) is the same format in C for microcontrollers. It needs no `malloc`; support
  for it is optional.
- [FlatBuffers](https://flatbuffers.dev/) lets the reader access fields in the buffer without a parsing step.
- [CBOR](https://www.rfc-editor.org/rfc/rfc8949.html) is self-describing, like a binary JSON, and designed for small code.

No, if the format is already fixed by a device, a standard or an interface control document (ICD). Each of these defines
its own bytes, and none of them will produce the 8 bytes above. If you are still designing the format, see
[How to design a binary protocol for a serial (UART) link](serial-protocol-design.md).

## When is it better to generate the code?

When there are many messages. For one or two, the code above is enough. With thirty, every field is an offset, a width, a
sign and a range that someone typed twice, and the document changes. Then keep the definition in one file and generate both
directions from it ([managing an ICD as code](icd-as-code.md) covers that file).

[WireForge](../GUIDE.md) is one such generator, for C99 and C++17 ([how to install it](../GUIDE.md#install)).
This is the same message as `node/project.yaml`:

```yaml
schema_version: 1
project: sensor_node
version: "1.0.0"
namespace: sensor_node
defaults: { endian: little }

messages:
  Reading:
    id: 0x01
    fields:
      - { name: node, type: u8, min: 1, max: 32, default: 1 }
      - { name: time_ms, type: u32, units: ms }
      - { name: temperature, type: i16, min: -4000, max: 12500, units: cdegC }
      - { name: status, type: u8 }
```

```sh
wireforge generate node -o gen --language c
```

This is the encoder in the generated `gen/sensor_node/model.c`; the decoder mirrors it:

```c
void sensor_node_Reading_encode(const sensor_node_Reading *value, wf_encoder *encoder)
{
    wf_enc_check_value(encoder, wf_check_range_s(((int64_t)(value->node)), 1U, 32U));
    wf_enc_unsigned(encoder, (uint64_t)(value->node), 1U);
    wf_enc_unsigned(encoder, (uint64_t)(value->time_ms), 4U);
    wf_enc_check_value(encoder, wf_check_range_s(((int64_t)(value->temperature)), -4000, 12500));
    wf_enc_signed(encoder, (int64_t)(value->temperature), 2U);
    wf_enc_unsigned(encoder, (uint64_t)(value->status), 1U);
}
```

You call it through `serialize` and `deserialize`, here in `app.c`:

```c
#include <stdio.h>
#include "sensor_node/model.h"

int main(void)
{
    sensor_node_Reading msg;
    uint8_t buf[sensor_node_Reading_MAX_WIRE_SIZE];
    size_t size = 0;

    sensor_node_Reading_init(&msg);
    msg.node = 3;
    msg.time_ms = 123456;
    msg.temperature = 2150;
    msg.status = 1;
    if (sensor_node_Reading_serialize(&msg, buf, sizeof buf, &size) != WF_OK) {
        return 1;
    }
    for (size_t i = 0; i < size; i++) {
        printf("%02X ", (unsigned)buf[i]);
    }
    printf("(%zu bytes)\n", size);

    if (sensor_node_Reading_deserialize(buf, size, &msg) != WF_OK) {
        return 1;
    }
    printf("temperature %d\n", msg.temperature);

    buf[0] = 33;
    printf("node 33 accepted: %d\n", sensor_node_Reading_deserialize(buf, size, &msg) == WF_OK);
    return 0;
}
```

```sh
gcc -std=c99 -Wall -Wextra -Wconversion -Werror -Igen -I"$(wireforge runtime-dir)" app.c gen/sensor_node/model.c -o app
./app
```

```text
03 40 E2 01 00 66 08 01 (8 bytes)
temperature 2150
node 33 accepted: 0
```

These are the same 8 bytes as the hand-written version, and the PowerPC build prints the same. One difference: on an error
the generated decoder may leave the message partly filled, so check the status before you use it.

What it does not do: it generates no languages other than C99 and C++17, and it does not add tags or versioning to your
format. [How WireForge compares](../COMPARISON.md) lists the alternatives. If you already have the struct in a header,
the [C header importer](../IMPORT.md#c-headers) turns it into a first version of the YAML file: names, fixed-width types,
arrays, enums and bit-field widths, plus the byte order you pass with `--endian`. Version 0.5.1 skips a struct with
`__attribute__((packed))` without a message; later versions import it. Comments are not read and message ids are
numbered from 1, so add the ranges and units and check the ids.

WireForge is free for development, evaluation and CI; production use needs a commercial license. The generated code and
its runtime are yours under MIT.

## Which approach solves what?

| Approach | Padding | Byte order | Alignment and aliasing | Bad values | Fits a fixed format |
|---|---|---|---|---|---|
| `memcpy` of the struct | sent, may leak | host's | safe | not checked | no |
| Packed struct and `memcpy` | removed | host's | risk with member pointers | not checked | only if the CPU matches |
| Cast of the receive buffer | misread | host's | undefined behavior | not checked | no |
| Shifts, field by field | none | defined by you | safe | you write the checks | yes |
| Protocol Buffers, nanopb, FlatBuffers, CBOR | not your concern | defined by the format | handled by the library | your ranges not checked | no |
| Generated from a definition | none | defined by you | safe | from the limits you give | yes |
