// Harness of `python -m wireforge.differential --kinds FS` for the generated C code of
// tests/models/payload_limits: one request per line, answered like the generated C++ harness.
#include "handlers.hpp"
#include "test_support.hpp"

#include <cstddef>
#include <cstdint>
#include <iostream>
#include <string>
#include <vector>

namespace {

using Bytes = std::vector<std::uint8_t>;

Bytes parse_hex(const std::string& text) {
    Bytes bytes;
    for (std::size_t index = 0U; index + 1U < text.size(); index += 2U) {
        bytes.push_back(static_cast<std::uint8_t>(std::stoul(text.substr(index, 2U), nullptr, 16)));
    }
    return bytes;
}

template <typename Loop> std::string answer(Loop& loop, const Bytes& bytes, bool streamed) {
    std::size_t frames = 0U;
    std::size_t errors = 0U;
    std::size_t offset = 0U;
    while (offset < bytes.size()) {
        const std::size_t rest = bytes.size() - offset;
        const std::size_t wanted = streamed ? 1U + (bytes.at(offset) % 13U) : rest;
        const std::size_t chunk = wanted < rest ? wanted : rest;
        static_cast<void>(loop.send_frame(&bytes.at(offset), chunk));
        const wf_poll_result polled = loop.poll();
        frames += polled.frames;
        errors += polled.errors;
        offset += chunk;
    }
    const bool empty = loop.recorder.count() == 0U || loop.recorder.last_size() == 0U;
    const std::string last =
        empty ? std::string("-")
              : wireforge_testing::hex(loop.recorder.last(), loop.recorder.last_size());
    return std::to_string(frames) + " " + std::to_string(errors) + " " + last;
}

template <typename Loop> std::string fresh(const Bytes& bytes, bool streamed) {
    Loop loop;
    return answer(loop, bytes, streamed);
}

std::string respond(const std::string& name, const Bytes& bytes, bool streamed) {
    constexpr std::size_t kCapacity = 256U;
    if (name == "uart") {
        return fresh<generated_tests::Loop_uart<kCapacity>>(bytes, streamed);
    }
    if (name == "wide") {
        return fresh<generated_tests::Loop_wide<kCapacity>>(bytes, streamed);
    }
    if (name == "open") {
        return fresh<generated_tests::Loop_open<kCapacity>>(bytes, streamed);
    }
    if (name == "trimmed") {
        return fresh<generated_tests::Loop_trimmed<kCapacity>>(bytes, streamed);
    }
    if (name == "strict") {
        return fresh<generated_tests::Loop_strict<kCapacity>>(bytes, streamed);
    }
    if (name == "bare") {
        return fresh<generated_tests::Loop_bare<kCapacity>>(bytes, streamed);
    }
    return "unknown";
}

} // namespace

int main() {
    std::string kind;
    std::string target;
    std::string text;
    while (std::cin >> kind >> target >> text) {
        std::cout << respond(target, parse_hex(text), kind == "S") << '\n';
    }
    return 0;
}
