---
title: "How to decode a custom binary protocol in Wireshark"
description: "Write a Lua dissector for your own binary protocol and bind it to a UDP or TCP port, or to a USER link type for bytes captured from a serial link."
---

# How to decode a custom binary protocol in Wireshark

Write a dissector: a Lua script that tells Wireshark where each field is. Bind it to the UDP or TCP port of your
protocol, or, for a capture without Ethernet such as a serial link, to a USER link type (DLT 147 to 162). Load the
script with `-X lua_script:` or put it in your personal Lua plugins folder. Nothing has to be compiled.

The commands below were run with tshark 4.2.2, the command line version of Wireshark, which loads the same scripts.

## The example protocol

The frame comes from a small sensor on a UART. Everything is little-endian.

| Offset | Size | Field | Content |
|---|---|---|---|
| 0 | 2 | sync | 0x55AA, sent as `AA 55` |
| 2 | 1 | length | number of payload bytes |
| 3 | 1 | msg_id | 0x01 = Reading |
| 4 | 8 | payload | node (u8), time_ms (u32), temperature (i16, 0.01 degC), status (u8) |
| 12 | 2 | crc | CRC-16, polynomial 0x1021, initial value 0xFFFF, over all bytes before it |

Node 3 at 123456 ms with 21.50 degC and status 1 gives:

```text
AA 55 08 01 03 40 E2 01 00 66 08 01 C7 6B
```

Why a frame looks like this: [designing a serial protocol](serial-protocol-design.md).

## How do you get serial data into Wireshark?

A UART does not produce a capture file. First record the bytes:

- **In the application:** write every buffer that you read or send to a log as well. This is the easiest way if
  you own one side.
- **On the wire:** connect the ground and the receive pin of a second serial adapter (with matching voltage levels) to
  the link. One receiver sees one direction.
- **With a logic analyzer:** decode the signal as UART and export the bytes, then convert the export to a hex dump.

Then turn the log into a capture with Wireshark's `text2pcap`. It reads hex dumps: an offset, then the bytes. Offset
zero starts a new packet; `-t` describes the time stamp in front. This is `serial.txt`:

```text
10:15:01.000 000000 AA 55 08 01 03 40 E2 01 00 66 08 01 C7 6B
10:15:02.000 000000 AA 55 08 01 03 40 E2 01 00 67 08 01 C7 6B
10:15:03.000 000000 AA 55 08 01 03 40 E2 01 00 66 08 01 C7 6B AA 55 08 01 04 A4 E2 01 00 F3 FD 00 26 1A
10:15:04.000 000000 AA 55 08 01 03 40 E2
```

Line 1 is good. Line 2 has one changed bit in the temperature, so its CRC is wrong. Line 3 holds two frames, and line 4
stops in the middle of one.

```sh
text2pcap -t "%H:%M:%S.%f" -l 147 serial.txt serial.pcapng
```

`-l 147` sets the link type to USER0. Without it, the packets count as Ethernet, and your sync word becomes part of a
MAC address. The types 147 to 162 (USER0 to USER15) are [reserved for private use like
this](https://wiki.wireshark.org/HowToDissectAnything).

For a raw binary log without time stamps, let `od` make the hex dump:

```sh
od -Ax -tx1 -v link.bin | text2pcap -l 147 - link.pcapng
```

The whole log becomes one packet. Above 262,144 bytes text2pcap splits it, and the frame at each cut is lost; use the
[recipe for longer logs](#a-trick-for-serial-logs-that-are-not-cut-at-frames).

## Why does Wireshark show only bytes?

Because nothing tells it what is inside. For the first packet of the new file,
`tshark -r serial.pcapng -c 1 -V` ends with:

```text
User encapsulation not handled: DLT=147, check your Preferences->Protocols->DLT_USER
    [Expert Info (Warning/Undecoded): User encapsulation not handled: DLT=147, check your Preferences->Protocols->DLT_USER]
        [User encapsulation not handled: DLT=147, check your Preferences->Protocols->DLT_USER]
        [Severity level: Warning]
        [Group: Undecoded]
Data (14 bytes)

0000  aa 55 08 01 03 40 e2 01 00 66 08 01 c7 6b         .U...@...f...k
    Data: aa5508010340e20100660801c76b
    [Length: 14]
```

A UDP or TCP port that no dissector claims also ends in `Data`. Wireshark needs a dissector and a binding.

## A complete Lua dissector

Save this as `sensor.lua`:

```lua
-- sensor.lua: AA 55 | length u8 | msg_id u8 | payload | CRC-16, little-endian
local sensor = Proto("sensor", "Sensor Node Link")

local f = {
  sync        = ProtoField.uint16("sensor.sync", "Sync", base.HEX),
  length      = ProtoField.uint8("sensor.length", "Payload length"),
  msg_id      = ProtoField.uint8("sensor.msg_id", "Message", base.HEX, { [0x01] = "Reading" }),
  node        = ProtoField.uint8("sensor.node", "Node"),
  time_ms     = ProtoField.uint32("sensor.time_ms", "Time (ms)"),
  temperature = ProtoField.double("sensor.temperature", "Temperature (degC)"),
  status      = ProtoField.uint8("sensor.status", "Status", base.HEX),
  payload     = ProtoField.bytes("sensor.payload", "Payload"),
  crc         = ProtoField.uint16("sensor.crc", "CRC", base.HEX),
  skipped     = ProtoField.bytes("sensor.skipped", "Skipped bytes"),
}
sensor.fields = f

local e = {
  crc    = ProtoExpert.new("sensor.bad_crc", "Wrong CRC", expert.group.CHECKSUM, expert.severity.ERROR),
  short  = ProtoExpert.new("sensor.cut_short", "Frame cut short", expert.group.MALFORMED, expert.severity.ERROR),
  length = ProtoExpert.new("sensor.bad_length", "Wrong payload length", expert.group.MALFORMED, expert.severity.ERROR),
  sync   = ProtoExpert.new("sensor.no_sync", "Bytes outside a frame", expert.group.SEQUENCE, expert.severity.WARN),
}
sensor.experts = e

local HEADER, TRAILER = 4, 2

-- CRC-16, polynomial 0x1021, initial value 0xFFFF. "bit" is built into Wireshark.
local function crc16(bytes)
  local crc = 0xFFFF
  for i = 0, bytes:len() - 1 do
    crc = bit.bxor(crc, bit.lshift(bytes:get_index(i), 8))
    for _ = 1, 8 do
      local top = bit.band(crc, 0x8000)
      crc = bit.band(bit.lshift(crc, 1), 0xFFFF)
      if top ~= 0 then crc = bit.bxor(crc, 0x1021) end
    end
  end
  return crc
end

-- Offset of the next AA 55 at or after "from", or the end of the data. A final AA may be half a sync word.
local function find_sync(tvb, from)
  local len = tvb:len()
  for i = from, len - 1 do
    if tvb(i, 1):uint() == 0xAA and (i + 1 == len or tvb(i + 1, 1):uint() == 0x55) then return i end
  end
  return len
end

local function dissect_reading(payload, tree)
  tree:add(f.node, payload(0, 1))
  tree:add_le(f.time_ms, payload(1, 4))
  tree:add(f.temperature, payload(5, 2), payload(5, 2):le_int() / 100)  -- signed, 0.01 degC per bit
  tree:add(f.status, payload(7, 1))
end

local function dissect_frame(frame, root)
  local length, msg_id = frame(2, 1):uint(), frame(3, 1):uint()
  local tree = root:add(sensor, frame(), "Sensor Node Link, message " .. msg_id)
  tree:add_le(f.sync, frame(0, 2))
  tree:add(f.length, frame(2, 1))
  tree:add(f.msg_id, frame(3, 1))

  if msg_id == 0x01 and length == 8 then
    dissect_reading(frame(HEADER, length), tree)
  elseif length > 0 then
    tree:add(f.payload, frame(HEADER, length))
  end
  if msg_id == 0x01 and length ~= 8 then
    tree:add_proto_expert_info(e.length, "Reading has 8 payload bytes, not " .. length)
  end

  local received = frame(HEADER + length, TRAILER)
  local computed = crc16(frame(0, HEADER + length):bytes())
  local item = tree:add_le(f.crc, received)
  if received:le_uint() == computed then
    item:append_text(" [correct]")
  else
    item:add_proto_expert_info(e.crc, string.format("Wrong CRC, expected 0x%04x", computed))
  end
end

function sensor.dissector(tvb, pinfo, root)
  pinfo.cols.protocol = "SENSOR"
  local offset, frames, total = 0, 0, tvb:len()

  while offset < total do
    local start = find_sync(tvb, offset)
    if start > offset then
      root:add(sensor, tvb(offset, start - offset)):add(f.skipped, tvb(offset, start - offset))
        :add_proto_expert_info(e.sync)
      offset = start
    end
    local left = total - offset
    if left == 0 then break end

    local size = left >= HEADER and HEADER + tvb(offset + 2, 1):uint() + TRAILER or nil
    if size == nil or size > left then
      if pinfo.can_desegment > 0 then  -- TCP: ask for the rest and continue at this frame
        pinfo.desegment_offset = offset
        pinfo.desegment_len = size and size - left or DESEGMENT_ONE_MORE_SEGMENT
        if frames == 0 then return end
      else                             -- UDP or a serial capture: the rest never comes
        root:add(sensor, tvb(offset)):add_proto_expert_info(e.short)
      end
      break
    end

    dissect_frame(tvb(offset, size):tvb(), root)
    offset, frames = offset + size, frames + 1
  end

  pinfo.cols.info = "[" .. frames .. (frames == 1 and " frame] " or " frames] ")
end

DissectorTable.get("wtap_encap"):add(wtap_encaps.USER0, sensor)  -- link type 147
DissectorTable.get("udp.port"):add(5000, sensor)
DissectorTable.get("tcp.port"):add(5000, sensor)
```

The parts that matter when you adapt it:

- **Fields:** each `ProtoField` has a name such as `sensor.temperature`, which you type in a display filter.
- **Byte order:** `add_le` reads the bytes as little-endian, `add` as big-endian.
- **Signed, scaled values:** `le_int()` reads the 16 bits as signed. The result divided by 100 is passed to `add` as
  the value, so filters work in degrees.
- **CRC:** a mismatch becomes an expert info, which is marked in the tree and can be filtered. This CRC of the text
  `123456789` is 0x29B1; test your function with it before you blame the link.
- **Several frames:** the loop runs to the end of the packet. Bytes in front of a sync word are shown as skipped.
- **A frame that is cut short** is reported for UDP and USER0. Over TCP Wireshark waits for the rest, so an unfinished
  frame at the end of the capture is not reported.

It trusts the length byte after any `AA 55`. If noise contains those two bytes, a false length of 255 hides 261 bytes, good
frames included, and the rest of a frame that is cut at their end. A real receiver should search again after a wrong CRC.

!!! note "Lua versions"
    Wireshark up to 4.2 uses Lua 5.1 or 5.2, and
    [4.4 moved to Lua 5.3 and 5.4](https://www.wireshark.org/docs/relnotes/wireshark-4.4.0.html). The operators `&`, `~`
    and `<<` exist only since Lua 5.3: tshark 4.2.2 refuses a script that contains them with a syntax error. The `bit`
    library used here is
    [part of every Wireshark that has Lua](https://www.wireshark.org/docs/wsdg_html_chunked/_bitwise_operations.html).
    This script was run in tshark 4.2.2 with Lua 5.2. For Lua 5.4, only the syntax and the CRC function were
    checked, outside Wireshark.

## What does the result look like?

```sh
tshark -X lua_script:sensor.lua -r serial.pcapng
```
```text
    1 0.000000000              →              SENSOR 14 [1 frame]
    2 1.000000000              →              SENSOR 14 [1 frame]
    3 2.000000000              →              SENSOR 28 [2 frames]
    4 3.000000000              →              SENSOR 7 [0 frames]
```

`-O sensor` prints the details of this protocol only. The good frame, with `-Y "frame.number == 1"`:

```text
Frame 1: 14 bytes on wire (112 bits), 14 bytes captured (112 bits) on interface Fake IF, text2pcap, id 0
Sensor Node Link, message 1
    Sync: 0x55aa
    Payload length: 8
    Message: Reading (0x01)
    Node: 3
    Time (ms): 123456
    Temperature (degC): 21.5
    Status: 0x01
    CRC: 0x6bc7 [correct]
```

The frame with the wrong CRC, found with `-Y "sensor.bad_crc"`:

```text
Frame 2: 14 bytes on wire (112 bits), 14 bytes captured (112 bits) on interface Fake IF, text2pcap, id 0
Sensor Node Link, message 1
    Sync: 0x55aa
    Payload length: 8
    Message: Reading (0x01)
    Node: 3
    Time (ms): 123456
    Temperature (degC): 21.51
    Status: 0x01
    CRC: 0x6bc7
        [Expert Info (Error/Checksum): Wrong CRC, expected 0x5cf7]
            [Wrong CRC, expected 0x5cf7]
            [Severity level: Error]
            [Group: Checksum]
```

The packet with two frames, with `-Y "frame.number == 3"`:

```text
Frame 3: 28 bytes on wire (224 bits), 28 bytes captured (224 bits) on interface Fake IF, text2pcap, id 0
Sensor Node Link, message 1
    Sync: 0x55aa
    Payload length: 8
    Message: Reading (0x01)
    Node: 3
    Time (ms): 123456
    Temperature (degC): 21.5
    Status: 0x01
    CRC: 0x6bc7 [correct]
Sensor Node Link, message 1
    Sync: 0x55aa
    Payload length: 8
    Message: Reading (0x01)
    Node: 4
    Time (ms): 123556
    Temperature (degC): -5.25
    Status: 0x00
    CRC: 0x1a26 [correct]
```

A display filter on a field:

```sh
tshark -X lua_script:sensor.lua -r serial.pcapng -Y "sensor.temperature < 0"
```
```text
    3 2.000000000              →              SENSOR 28 [2 frames]
```

A filter selects packets, not frames: packet 3 also holds a reading of 21.5 degC. The values as a table:

```sh
tshark -X lua_script:sensor.lua -r serial.pcapng -T fields -E header=y \
  -e frame.number -e sensor.node -e sensor.temperature
```
```text
frame.number	sensor.node	sensor.temperature
1	3	21.5
2	3	21.51
3	3,4	21.5,-5.25
4
```

## How do you bind it to a link type or a port?

The last three lines of the script do it: USER0 for the serial capture, UDP port 5000 and TCP port 5000. Port 5000 is
only an example. The script also works without its `wtap_encap` line if you fill in the table yourself: *Edit >
Preferences > Protocols > DLT_USER > Encapsulations Table*, DLT 147, payload dissector `sensor`
([User's Guide](https://www.wireshark.org/docs/wsug_html_chunked/ChUserDLTsSection.html)). With tshark:

```sh
tshark -X lua_script:sensor.lua -o 'uat:user_dlts:"User 0 (DLT=147)","sensor","0","","0",""' -r serial.pcapng
```

## What changes with TCP?

A TCP segment can end in the middle of a frame, or hold many. The dissector handles this with two fields of `pinfo`:

- `desegment_offset`: where the unfinished frame starts.
- `desegment_len`: how many bytes are missing, or `DESEGMENT_ONE_MORE_SEGMENT` if even the header is incomplete.

Wireshark calls the dissector again, from that offset, when more data is there. The script asks only if
`pinfo.can_desegment` is above zero, as it was here over TCP but not for USER0. The
[Wireshark wiki](https://wiki.wireshark.org/Lua/Dissectors) lists the rules.

If the frames always follow each other without garbage, the helper
[`dissect_tcp_pdus`](https://www.wireshark.org/docs/wsdg_html_chunked/lua_module_Proto.html) is shorter. It takes the
header size, a function for the length of the whole frame, and one that dissects a frame. It does not check the sync
word, and this version of the dissector should be bound to the TCP port only:

```lua
local function frame_length(tvb, pinfo, offset)
  return 4 + tvb(offset + 2, 1):uint() + 2
end

function sensor.dissector(tvb, pinfo, tree)
  dissect_tcp_pdus(tvb, tree, 4, frame_length, dissect_one)  -- dissect_one(tvb, pinfo, tree) returns tvb:len()
  return tvb:len()
end
```

### A trick for serial logs that are not cut at frames

A serial read returns whatever has arrived, so the lines of a real log rarely match the frames, and Wireshark does not
join packets of a USER link type. Let text2pcap add a dummy TCP header, and TCP reassembly does the work. This is
`chunks.txt`, two frames in three pieces:

```text
10:15:01.000 000000 AA 55 08 01 03
10:15:01.001 000000 40 E2 01 00 66 08 01 C7 6B AA
10:15:01.002 000000 55 08 01 04 A4 E2 01 00 F3 FD 00 26 1A
```
```sh
text2pcap -t "%H:%M:%S.%f" -T 5000,5000 chunks.txt chunks.pcapng
tshark -X lua_script:sensor.lua -r chunks.pcapng -Y sensor -T fields -E header=y \
  -e frame.number -e sensor.node -e sensor.temperature
```
```text
frame.number	sensor.node	sensor.temperature
2	3	21.5
3	4	-5.25
```

For a log with both directions, put `I` or `O` in front of each time stamp and add `-D`; each direction is then
reassembled separately.

The same trick reads a long binary log. GNU `od` prints 1024 bytes per line, and `sed` makes each line a packet:

```sh
od -An -tx1 -v -w1024 link.bin | sed 's/^/000000/' | text2pcap -T 5000,5000 - long.pcapng
```

With a log of 280,005 bytes, all 20,000 frames were decoded.

## Where do you put the plugin?

Put `sensor.lua` in the personal Lua plugins folder, and Wireshark and tshark load it at every start. It is
`~/.local/lib/wireshark/plugins` on Linux and `%APPDATA%\Wireshark\plugins` on Windows
([User's Guide](https://www.wireshark.org/docs/wsug_html_chunked/ChPluginFolders.html)). *Help > About Wireshark >
Folders* and `tshark -G folders` show the path on your machine. After an edit, press Ctrl+Shift+L (*Analyze > Reload
Lua Plugins*) instead of restarting.

## Why does the dissector not work?

| What you see | Usual reason |
|---|---|
| `User encapsulation not handled: DLT=147` | the script is not loaded, or not bound to USER0 |
| The same with another number | the capture has another USER type than the one you bound |
| `Data` on a UDP or TCP port | wrong port; change it in the script |
| `Lua: Error during loading` or `Lua: syntax error` | a script error, with file and line; the rest did not run |
| `Lua Error: ... Range is out of bounds` in the packet | the script reads past the end; check the length first |
| `there cannot be two protocols with the same description` | loaded twice, from the plugins folder and with `-X` |
| Nothing changes, and the only message is `Running as user "root"` | tshark is running as root: here, 4.2.2 then ignored the script without saying so |

## Can the dissector be generated?

A hand-written dissector is a second description of the protocol and can go out of date. WireForge keeps the protocol in
one YAML project and generates C or C++ code, tests and a Wireshark dissector from it. It is free for development,
evaluation and CI; production use needs a commercial license. The generated code and its runtime are MIT.

The project for this frame, `sensor_node`, is
[shown in the serial protocol guide](serial-protocol-design.md#how-can-the-definition-stay-the-same-as-the-code).

```sh
wireforge wireshark sensor_node -o sensor_node.lua
tshark -X lua_script:sensor_node.lua -o sensor_node_uart.user_dlt:USER0 -r serial.pcapng -O sensor_node_uart
```

Packet 2 of the same capture, the one with the wrong CRC:

```text
Frame 2: 14 bytes on wire (112 bits), 14 bytes captured (112 bits) on interface Fake IF, text2pcap, id 0
sensor_node 1.0.0 uart 1.0.0 (WireForge), Reading
    Header
        sync: 0x55aa
        length: 8
        msg_id: 0x01
    Reading
        node: 3
        time_ms [ms]: 123456
        temperature [cdegC]: 2151
        status: 1
    Trailer
        crc: 0x6bc7
            [Expert Info (Error/Checksum): [ChecksumMismatch] received 0x6BC7, computed 0x5CF7]
                [[ChecksumMismatch] received 0x6BC7, computed 0x5CF7]
                [Severity level: Error]
                [Group: Checksum]
```

The temperature is the raw value in the project's unit, `cdegC`; the script above converts it. The generated dissector
also checks the range of each value, constants, the length and unknown message ids. In this frame the CRC is correct,
but node is 40, and the project allows 1 to 32 (other lines left out):

```text
        node: 40
            [Expert Info (Error/Protocol): [OutOfRange] 40 is above 32]
                [[OutOfRange] 40 is above 32]
                [Severity level: Error]
                [Group: Protocol]
```

The [problems](../WIRESHARK.md#decode-problems) are named like the status codes of the generated decoder. The
[limits](../WIRESHARK.md#limits):

- It does not recognize the protocol by itself. You bind it by port, USER link type or *Decode As*.
- Over UDP, a frame that does not fit into one datagram is reported as truncated.
- Wireshark 3.6 is the oldest version it is tested with.
- A [custom checksum](../WIRESHARK.md#checksums), other than a CRC, is verified only if you supply a
  Lua function for it.

## When is a C dissector the better choice?

- **Large captures or live traffic at a high rate:** the Wireshark wiki calls Lua
  [several times slower than C](https://wiki.wireshark.org/Lua), and useful for prototypes.
- **A public protocol** that you want to contribute to Wireshark, so that every user has it.

The price is a build: a C plugin is
[compiled with the Wireshark sources](https://www.wireshark.org/docs/wsdg_html_chunked/ChDissectAdd.html), for each
platform and each minor version of Wireshark (the folder is `plugins/4.2` here).
