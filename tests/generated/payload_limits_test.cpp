// The generated receivers check the length of a frame against its message id (tests/models/
// payload_limits). Every stream goes through the generated C++ and the generated C link.
#include "payload_limits/interfaces/bare.hpp"
#include "payload_limits/interfaces/strict.hpp"
#include "payload_limits/interfaces/uart.hpp"
#include "wireforge/transport.hpp"

#include <algorithm>
#include <array>
#include <cstddef>
#include <cstdint>
#include <gtest/gtest.h>
#include <iterator>
#include <utility>
#include <vector>

extern "C" {
#include "payload_limits/interfaces/bare.h"
#include "payload_limits/interfaces/strict.h"
#include "payload_limits/interfaces/uart.h"
}

namespace {

namespace bare = models::limits::bare;
namespace strict = models::limits::strict;
namespace uart = models::limits::uart;
using models::limits::Cmd;
using models::limits::Reading;
using wireforge::Span;
using wireforge::Status;
using wireforge::UnhandledFrame;
using wireforge::UnhandledReason;
using Bytes = std::vector<std::uint8_t>;
using Times = std::vector<std::uint32_t>;

// The stream of issue 56: time_ms 123456, a wrong length, 123656 and 123756.
Bytes first() {
    return {0xAA, 0x55, 0x08, 0x01, 0x03, 0x40, 0xE2, 0x01, 0x00, 0x66, 0x08, 0x01, 0xC7, 0x6B};
}
// Length 12 instead of 8, and a CRC that matches at that length: it covers the next header.
Bytes wrong_length() {
    return {0xAA, 0x55, 0x0C, 0x01, 0x03, 0xF0, 0xF9, 0x01, 0x00, 0x66, 0x08, 0x01, 0xE2, 0xB2};
}
Bytes second() {
    return {0xAA, 0x55, 0x08, 0x01, 0x03, 0x08, 0xE3, 0x01, 0x00, 0x66, 0x08, 0x01, 0x26, 0x60};
}
Bytes third() {
    return {0xAA, 0x55, 0x08, 0x01, 0x03, 0x6C, 0xE3, 0x01, 0x00, 0x66, 0x08, 0x01, 0xFA, 0x12};
}

Bytes concat(std::initializer_list<Bytes> parts) {
    Bytes result;
    for (const Bytes& part : parts) {
        result.insert(result.end(), part.begin(), part.end());
    }
    return result;
}

// What a receiver reported; the statuses of C and C++ have the same values.
struct Report {
    Times times;
    std::size_t errors = 0U;
    int last_error = 0;
    std::size_t rejected = 0U;
    std::size_t decode_errors = 0U;
    std::size_t unknown_ids = 0U;
};

bool operator==(const Report& lhs, const Report& rhs) {
    return lhs.times == rhs.times && lhs.errors == rhs.errors && lhs.last_error == rhs.last_error &&
           lhs.rejected == rhs.rejected && lhs.decode_errors == rhs.decode_errors &&
           lhs.unknown_ids == rhs.unknown_ids;
}

// Writes what it receives into a report.
template <typename Base> class Reporter final : public Base {
public:
    explicit Reporter(Report& report) noexcept : report_(&report) {}
    void onReadingReceived(const Reading& message) noexcept override {
        report_->times.push_back(message.time_ms);
    }
    void onUnhandled(const UnhandledFrame& frame) noexcept override {
        report_->unknown_ids += frame.reason == UnhandledReason::UnknownMessageId ? 1U : 0U;
    }

private:
    Report* report_;
};

// Records the codes of the Cmd messages in place of times.
class CodeReporter final : public bare::Handler {
public:
    explicit CodeReporter(Report& report) noexcept : report_(&report) {}
    void onCmdReceived(const Cmd& message) noexcept override {
        report_->times.push_back(message.code);
    }
    void onReadingReceived(const Reading& /*message*/) noexcept override {}

private:
    Report* report_;
};

// Hands `chunk` bytes at a time to `feed`, which delivers them and polls.
template <typename Feed> void in_chunks(const Bytes& stream, std::size_t chunk, Feed feed) {
    for (std::size_t offset = 0U; offset < stream.size(); offset += chunk) {
        feed(&stream.at(offset), std::min(chunk, stream.size() - offset));
    }
}

template <typename Link, typename Decoder, typename Dispatcher>
void run_link(Report& report, Decoder& decoder, const Dispatcher& dispatcher, const Bytes& stream,
              std::size_t chunk) {
    wireforge::LoopbackTransport<256> transport;
    Link link(transport, decoder, dispatcher);
    in_chunks(stream, chunk, [&](const std::uint8_t* bytes, std::size_t size) {
        static_cast<void>(link.send_frame(Span<const std::uint8_t>(bytes, size)));
        const wireforge::PollResult polled = link.poll();
        report.errors += polled.errors;
        report.last_error =
            polled.errors > 0U ? static_cast<int>(polled.last_error) : report.last_error;
    });
    report.rejected = link.counters().rx_rejected.load();
    report.decode_errors = link.counters().rx_decode_errors.load();
}

using UartLink = uart::Link<wireforge::LoopbackTransport<256>>;
using BareLink = bare::Link<wireforge::LoopbackTransport<256>>;
using StrictLink = strict::Link<wireforge::LoopbackTransport<256>>;

Report run_cpp(const Bytes& stream, std::size_t chunk) {
    Report report;
    Reporter<uart::Handler> handler(report);
    uart::Endpoint endpoint(handler);
    run_link<UartLink>(report, endpoint.decoder(), endpoint.dispatcher(), stream, chunk);
    return report;
}

// The same endpoint with a decoder made from the frame format alone, as before the limits.
Report run_cpp_without_limits(const Bytes& stream, std::size_t chunk) {
    Report report;
    Reporter<uart::Handler> handler(report);
    const uart::Endpoint endpoint(handler);
    uart::Decoder decoder(uart::kFrameFormat);
    run_link<UartLink>(report, decoder, endpoint.dispatcher(), stream, chunk);
    return report;
}

Report run_cpp_strict(const Bytes& stream, std::size_t chunk) {
    Report report;
    Reporter<strict::Handler> handler(report);
    strict::Endpoint endpoint(handler);
    run_link<StrictLink>(report, endpoint.decoder(), endpoint.dispatcher(), stream, chunk);
    return report;
}

Report run_cpp_bare(const Bytes& stream, std::size_t chunk) {
    Report report;
    CodeReporter handler(report);
    bare::Endpoint endpoint(handler);
    run_link<BareLink>(report, endpoint.decoder(), endpoint.dispatcher(), stream, chunk);
    return report;
}

// A C transport that hands out the bytes of one chunk.
struct Source {
    const std::uint8_t* bytes = nullptr;
    std::size_t size = 0U;
};

std::size_t accept_all(void* /*context*/, const std::uint8_t* /*bytes*/, std::size_t length) {
    return length;
}

std::size_t read_source(void* context, std::uint8_t* buffer, std::size_t capacity) {
    auto* source = static_cast<Source*>(context);
    const std::size_t count = std::min(capacity, source->size);
    std::copy_n(source->bytes, count, buffer);
    source->bytes = std::next(source->bytes, static_cast<std::ptrdiff_t>(count));
    source->size -= count;
    return count;
}

void keep_time(void* context, const models_limits_Reading* message) {
    static_cast<Report*>(context)->times.push_back(message->time_ms);
}

void keep_code(void* context, const models_limits_Cmd* message) {
    static_cast<Report*>(context)->times.push_back(message->code);
}

void keep_unhandled(void* context, const wf_unhandled_frame* frame) {
    static_cast<Report*>(context)->unknown_ids +=
        frame->reason == WF_UNHANDLED_UNKNOWN_MESSAGE_ID ? 1U : 0U;
}

template <typename Handler> void set_callbacks(Handler& handler) {
    handler.on_Reading_received = keep_time;
}
void set_callbacks(models_limits_bare_handler& handler) {
    handler.on_Cmd_received = keep_code;
}

template <typename Link, typename Handler>
Report run_c_link(const Bytes& stream, std::size_t chunk,
                  void (*init)(Link*, const wf_transport*, const Handler*),
                  wf_poll_result (*poll)(Link*)) {
    Report report;
    Source source;
    const wf_transport transport{&source, accept_all, read_source};
    Handler handler{};
    handler.context = &report;
    set_callbacks(handler);
    handler.on_unhandled = keep_unhandled;
    Link link{};
    init(&link, &transport, &handler);
    in_chunks(stream, chunk, [&](const std::uint8_t* bytes, std::size_t size) {
        source = Source{bytes, size};
        const wf_poll_result polled = poll(&link);
        report.errors += polled.errors;
        report.last_error =
            polled.errors > 0U ? static_cast<int>(polled.last_error) : report.last_error;
    });
    report.rejected = link.link.counters.rx_rejected;
    report.decode_errors = link.link.counters.rx_decode_errors;
    return report;
}

Report run_c(const Bytes& stream, std::size_t chunk) {
    return run_c_link(stream, chunk, models_limits_uart_link_init, models_limits_uart_link_poll);
}

Report run_c_strict(const Bytes& stream, std::size_t chunk) {
    return run_c_link(stream, chunk, models_limits_strict_link_init,
                      models_limits_strict_link_poll);
}

Report run_c_bare(const Bytes& stream, std::size_t chunk) {
    return run_c_link(stream, chunk, models_limits_bare_link_init, models_limits_bare_link_poll);
}

constexpr std::array<std::size_t, 9> kChunks{1U, 2U, 3U, 4U, 5U, 7U, 13U, 14U, 56U};

Report expected(Times times, Status last_error, std::size_t rejected, std::size_t unknown_ids) {
    Report report;
    report.times = std::move(times);
    report.errors = rejected + unknown_ids;
    report.last_error = static_cast<int>(last_error);
    report.rejected = rejected;
    report.unknown_ids = unknown_ids;
    return report;
}

TEST(PayloadLimits, FrameInsideAFrameOfWrongLengthIsDelivered) {
    const Bytes stream = concat({first(), wrong_length(), second(), third()});
    const Report all = expected({123456U, 123656U, 123756U}, Status::InvalidLength, 1U, 0U);
    for (const std::size_t chunk : kChunks) {
        EXPECT_TRUE(run_cpp(stream, chunk) == all) << "chunks of " << chunk;
        EXPECT_TRUE(run_c(stream, chunk) == all) << "C, chunks of " << chunk;
    }
    EXPECT_EQ(run_cpp_without_limits(stream, 5U).times, (Times{123456U, 123756U}));
}

TEST(PayloadLimits, DamagedLengthShortensTheWait) {
    Bytes damaged = first();
    damaged.at(2) = 0x18U; // 24 payload bytes: two more frames would have to arrive first
    const Bytes stream = concat({damaged, second()});
    const Report delivered = expected({123656U}, Status::InvalidLength, 1U, 0U);
    for (const std::size_t chunk : kChunks) {
        EXPECT_TRUE(run_cpp(stream, chunk) == delivered) << "with its own last byte, " << chunk;
        EXPECT_TRUE(run_c(stream, chunk) == delivered) << "C, chunks of " << chunk;
        EXPECT_TRUE(run_cpp_without_limits(stream, chunk) == Report{}) << "still waits";
    }
}

TEST(PayloadLimits, UnknownMessageIdsOfAnySizeStillArrive) {
    using Crc = models::limits::checksums::crc16;
    const Report unknown = expected({123756U}, Status::UnknownMessageId, 0U, 1U);
    for (std::size_t size = 0U; size <= 26U; ++size) {
        Bytes frame{0xAA, 0x55, static_cast<std::uint8_t>(size), 0x02};
        frame.resize(frame.size() + size, 0x11U);
        const std::uint64_t crc =
            Crc::compute(Span<const std::uint8_t>(frame.data(), frame.size()));
        frame.push_back(static_cast<std::uint8_t>(crc & 0xFFU));
        frame.push_back(static_cast<std::uint8_t>(crc >> 8U));
        const Bytes stream = concat({frame, third()});
        EXPECT_TRUE(run_cpp(stream, 5U) == unknown) << size;
        EXPECT_TRUE(run_c(stream, 5U) == unknown) << size;
    }
}

TEST(PayloadLimits, WithoutAChecksumNoFrameIsLostToAFalseHeader) {
    // The payload of the first frame is four bytes too long and contains 7E 0A 63. Were its length
    // refused, a frame of 10 payload bytes would start there and take both good frames with it.
    const Bytes stream{0x7E, 0x0C, 0x01, 0x01, 0x00, 0x00, 0x00, 0x02, 0x00, 0x00, 0x00, 0x7E, 0x0A,
                       0x63, 0x00, 0x7E, 0x02, 0x02, 0xAA, 0xBB, 0x7E, 0x02, 0x02, 0xCC, 0xDD};
    Report both = expected({0xBBAAU, 0xDDCCU}, Status::TrailingBytes, 0U, 0U);
    both.errors = 1U;
    both.decode_errors = 1U;
    for (const std::size_t chunk : kChunks) {
        EXPECT_TRUE(run_cpp_bare(stream, chunk) == both) << "chunks of " << chunk;
        EXPECT_TRUE(run_c_bare(stream, chunk) == both) << "C, chunks of " << chunk;
    }
}

TEST(PayloadLimits, WithoutResyncNothingChanges) {
    // The frame of wrong length is consumed as a whole, a decode error, and what follows is not
    // dropped: a refusal by the frame decoder would drop everything that has arrived.
    const Bytes stream = concat({first(), wrong_length(), second(), third()});
    const Report cpp = run_cpp_strict(stream, 64U);
    EXPECT_EQ(cpp.times.front(), 123456U);
    EXPECT_EQ(cpp.decode_errors, 1U);
    EXPECT_TRUE(run_c_strict(stream, 64U) == cpp);
}

} // namespace
