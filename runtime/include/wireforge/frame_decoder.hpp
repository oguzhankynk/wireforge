/**
 * @file frame_decoder.hpp
 * @brief Extracts complete frames from a byte ring: sync + length, fixed size and length-prefixed
 *        framing, optional checksum verification and resynchronisation.
 */
#ifndef WIREFORGE_FRAME_DECODER_HPP
#define WIREFORGE_FRAME_DECODER_HPP

#include "wireforge/byte_io.hpp"
#include "wireforge/checksum.hpp"
#include "wireforge/frame_layout.hpp"
#include "wireforge/lock.hpp"
#include "wireforge/span.hpp"
#include "wireforge/status.hpp"

#include <array>
#include <cstddef>
#include <cstdint>
#include <type_traits>

namespace wireforge {

/// @brief How frame boundaries are found in the byte stream.
enum class FramingKind : std::uint8_t {
    Fixed,          ///< Every frame has the same size (an optional sync field is still checked).
    SyncLength,     ///< A sync field marks the frame start; a length field gives its size.
    LengthPrefixed, ///< A length field at the frame start gives its size; no sync field.
};

/// @brief What the length field of a frame counts.
enum class LengthCounts : std::uint8_t {
    Payload,           ///< Payload bytes only.
    PayloadAndTrailer, ///< Payload and trailer bytes.
    Frame,             ///< The whole frame, header and trailer included.
};

/// @brief Which bytes a frame checksum covers.
enum class ChecksumCoverage : std::uint8_t {
    HeaderAndPayload, ///< From the first header byte to the end of the payload.
    Payload,          ///< The payload only.
};

/**
 * @brief Layout of the frames of one interface.
 *
 * Sync and length fields are whole bytes inside the header and use the frame byte order. When the
 * decoder's checksum type is not NoChecksum, the checksum is a trailer field of the checksum's
 * size.
 */
struct FrameFormat {
    FramingKind kind;                 ///< Framing method.
    Endian endian;                    ///< Byte order of the sync, length and checksum fields.
    std::size_t header_size;          ///< Header bytes.
    std::size_t trailer_size;         ///< Trailer bytes.
    std::size_t max_frame_size;       ///< Largest frame; the frame size for FramingKind::Fixed.
    FieldLocation sync;               ///< Sync field; required for FramingKind::SyncLength.
    std::uint64_t sync_value;         ///< Expected value of the sync field.
    FieldLocation length;             ///< Length field; required unless the framing is fixed.
    LengthCounts length_counts;       ///< Meaning of the length field.
    std::size_t checksum_offset;      ///< Offset of the checksum inside the trailer.
    ChecksumCoverage checksum_covers; ///< Bytes covered by the checksum.
    bool resync; ///< On errors skip one byte and rescan; otherwise drop all buffered bytes.
};

/// @brief Value of PayloadLimit::max_size for "no upper limit".
inline constexpr std::uint16_t kNoPayloadMaximum = 0xFFFFU;

/// @brief The payload sizes that are possible for one message id (8 bytes of ROM per message).
struct PayloadLimit {
    std::uint32_t message_id; ///< Message id as read from the header.
    std::uint16_t min_size;   ///< Smallest payload in bytes.
    std::uint16_t max_size;   ///< Largest payload in bytes; kNoPayloadMaximum: no upper limit.
};

/**
 * @brief Makes a PayloadLimit from sizes of any width.
 *
 * A size that does not fit 16 bits makes the limit weaker, never stricter: a maximum becomes "no
 * upper limit" and a minimum becomes 65535.
 */
[[nodiscard]] constexpr PayloadLimit payload_limit(std::uint32_t message_id, std::size_t min_size,
                                                   std::size_t max_size) noexcept {
    constexpr std::size_t kLargest = kNoPayloadMaximum;
    return PayloadLimit{message_id,
                        static_cast<std::uint16_t>(min_size < kLargest ? min_size : kLargest),
                        static_cast<std::uint16_t>(max_size < kLargest ? max_size : kLargest)};
}

/**
 * @brief Where the message id is in the header and which payload sizes each id can have.
 *
 * The entries are sorted by message id and each id occurs once. An id that is not found has no
 * limits, so messages the receiver does not know pass the decoder as without a table.
 */
struct PayloadLimitTable {
    FieldLocation message_id{};       ///< Message id field, in the frame byte order.
    Span<const PayloadLimit> entries; ///< The limits, sorted by message id.
};

/**
 * @brief true when a payload of @p size bytes is possible for message @p message_id.
 *
 * Binary search: at most one step per doubling of the number of entries.
 */
[[nodiscard]] constexpr bool payload_size_possible(Span<const PayloadLimit> entries,
                                                   std::uint64_t message_id,
                                                   std::size_t size) noexcept {
    std::size_t low = 0U;
    std::size_t high = entries.size();
    while (low < high) {
        const std::size_t middle = low + ((high - low) / 2U);
        if (entries[middle].message_id < message_id) {
            low = middle + 1U;
        } else {
            high = middle;
        }
    }
    if (low == entries.size() || entries[low].message_id != message_id) {
        return true;
    }
    const PayloadLimit& limit = entries[low];
    return size >= limit.min_size &&
           (limit.max_size == kNoPayloadMaximum || size <= limit.max_size);
}

/// @brief Checksum type meaning "frames carry no checksum".
struct NoChecksum {};

/// @brief Statistics of a FrameDecoder; readable from any thread.
struct FrameCounters {
    RelaxedCounter frames;          ///< Frames delivered.
    RelaxedCounter discarded_bytes; ///< Bytes dropped while searching for a frame start.
    RelaxedCounter length_errors;   ///< Frames rejected because of their length field.
    RelaxedCounter checksum_errors; ///< Frames rejected because of their checksum.
    RelaxedCounter overflow_errors; ///< Frames that did not fit the output buffer.
};

/**
 * @brief Finds frames in a byte ring and copies each complete frame to a caller buffer.
 *
 * Incomplete frames stay in the ring until more bytes arrive, so the result does not depend on how
 * the stream was chunked. The ring must provide `size()`, `capacity()`,
 * `peek(Span<std::uint8_t>, std::size_t)` and `consume(std::size_t)` (SpscByteRing,
 * LockedByteRing). Use one decoder per ring, called from the ring's consumer thread.
 * @tparam Checksum Checksum algorithm of the trailer, or NoChecksum.
 */
template <typename Checksum = NoChecksum> class FrameDecoder {
    static constexpr bool kHasChecksum = !std::is_same_v<Checksum, NoChecksum>;
    static_assert(!kHasChecksum || is_checksum_v<Checksum>,
                  "Checksum must be NoChecksum or satisfy the checksum contract");

public:
    /// @brief Creates a decoder for @p format; check valid() before use.
    explicit constexpr FrameDecoder(const FrameFormat& format) noexcept : format_(format) {}

    /**
     * @brief Creates a decoder that also checks the length against the message id.
     *
     * A frame whose length gives a payload size outside the limits of its message id is rejected
     * with Status::InvalidLength as soon as its header is complete, before the rest of the frame
     * arrives. Meant for formats with a sync field and `resync`: without them the rejection of a
     * whole but wrong frame costs the frames after it.
     * @param format Layout of the frames; check valid() before use.
     * @param limits Payload sizes per message id; the table and its entries must outlive the
     *               decoder.
     */
    constexpr FrameDecoder(const FrameFormat& format, const PayloadLimitTable& limits) noexcept
        : format_(format), limits_(&limits) {}
    /// @brief A temporary table would not outlive the decoder.
    FrameDecoder(const FrameFormat& format, const PayloadLimitTable&& limits) = delete;

    /// @brief true when the format is consistent (field positions, sizes, checksum placement).
    [[nodiscard]] constexpr bool valid() const noexcept {
        const FrameFormat& fmt = format_;
        const std::size_t overhead = fmt.header_size + fmt.trailer_size;
        const bool sized = fmt.max_frame_size >= overhead && fmt.max_frame_size > 0U;
        const bool sync_ok =
            field_ok(fmt.sync) && (fmt.kind != FramingKind::SyncLength || fmt.sync.width != 0U);
        const bool length_ok =
            field_ok(fmt.length) && (fmt.kind == FramingKind::Fixed || fmt.length.width != 0U);
        const bool limits_ok = limits_ == nullptr || field_ok(limits_->message_id);
        return sized && sync_ok && length_ok && limits_ok && checksum_ok();
    }

    /**
     * @brief Extracts the next frame from @p ring.
     * @param ring Byte source; bytes of delivered and rejected frames are consumed.
     * @param out Destination of the frame (header, payload and trailer).
     * @param[out] frame_size Size of the delivered frame; 0 unless Status::Ok is returned.
     * @return Status::Ok when a frame was copied to @p out;
     *         Status::Truncated when more bytes are needed (call again after the next write);
     *         Status::InvalidLength, Status::ChecksumMismatch or Status::BufferTooSmall when a
     *         frame was rejected (call again to continue with the following bytes);
     *         Status::InvalidState when the format is not valid().
     */
    template <typename Ring>
    Status next(Ring& ring, Span<std::uint8_t> out, std::size_t& frame_size) noexcept {
        frame_size = 0U;
        if (!valid()) {
            return Status::InvalidState;
        }
        for (;;) {
            if (ring.size() < format_.header_size || ring.size() == 0U) {
                return Status::Truncated;
            }
            if (!sync_matches(ring)) {
                counters_.discarded_bytes.add(ring.consume(1U));
                continue;
            }
            std::size_t total = 0U;
            Status status = frame_length(ring, total);
            if (status == Status::Ok && (ring.capacity() < total || !size_possible(ring, total))) {
                status = Status::InvalidLength;
            }
            if (status != Status::Ok) {
                counters_.length_errors.increment();
                return reject(ring, status);
            }
            if (ring.size() < total) {
                return Status::Truncated;
            }
            if (out.size() < total) {
                counters_.overflow_errors.increment();
                return reject(ring, Status::BufferTooSmall);
            }
            const Span<std::uint8_t> frame = out.first(total);
            static_cast<void>(ring.peek(frame, 0U));
            if (!checksum_matches(Span<const std::uint8_t>(frame))) {
                counters_.checksum_errors.increment();
                return reject(ring, Status::ChecksumMismatch);
            }
            static_cast<void>(ring.consume(total));
            counters_.frames.increment();
            frame_size = total;
            return Status::Ok;
        }
    }

    /// @brief Statistics since construction or the last reset_counters().
    [[nodiscard]] const FrameCounters& counters() const noexcept { return counters_; }

    /// @brief Sets every counter to zero.
    void reset_counters() noexcept {
        counters_.frames.reset();
        counters_.discarded_bytes.reset();
        counters_.length_errors.reset();
        counters_.checksum_errors.reset();
        counters_.overflow_errors.reset();
    }

    /// @brief The format this decoder was created with.
    [[nodiscard]] constexpr const FrameFormat& format() const noexcept { return format_; }

private:
    [[nodiscard]] constexpr bool field_ok(const FieldLocation& field) const noexcept {
        return field.width == 0U ||
               (valid_width(field.width) && field.offset <= format_.header_size &&
                format_.header_size - field.offset >= field.width);
    }

    [[nodiscard]] constexpr bool checksum_ok() const noexcept {
        if constexpr (kHasChecksum) {
            return format_.checksum_offset <= format_.trailer_size &&
                   format_.trailer_size - format_.checksum_offset >= Checksum::kSize;
        } else {
            return true;
        }
    }

    template <typename Ring>
    [[nodiscard]] std::uint64_t peek_field(const Ring& ring,
                                           const FieldLocation& field) const noexcept {
        std::array<std::uint8_t, kMaxWidth> bytes{};
        const Span<std::uint8_t> view = Span<std::uint8_t>(bytes).first(field.width);
        static_cast<void>(ring.peek(view, field.offset));
        return load_unsigned(Span<const std::uint8_t>(view), field.width, format_.endian);
    }

    template <typename Ring> [[nodiscard]] bool sync_matches(const Ring& ring) const noexcept {
        if (format_.sync.width == 0U) {
            return true;
        }
        return peek_field(ring, format_.sync) == format_.sync_value;
    }

    template <typename Ring>
    Status frame_length(const Ring& ring, std::size_t& total) const noexcept {
        const std::size_t overhead = format_.header_size + format_.trailer_size;
        if (format_.kind == FramingKind::Fixed) {
            total = format_.max_frame_size;
            return Status::Ok;
        }
        const std::uint64_t length = peek_field(ring, format_.length);
        if (length > format_.max_frame_size) {
            return Status::InvalidLength;
        }
        const auto value = static_cast<std::size_t>(length);
        // An if chain: a switch over every LengthCounts value needs a default label that
        // -Wcovered-switch-default rejects.
        if (format_.length_counts == LengthCounts::Payload) {
            total = overhead + value;
        } else if (format_.length_counts == LengthCounts::PayloadAndTrailer) {
            total = format_.header_size + value;
        } else {
            total = value;
        }
        return total >= overhead && total <= format_.max_frame_size ? Status::Ok
                                                                    : Status::InvalidLength;
    }

    // Whether the message id of the header can have the payload of a frame of @p total bytes, which
    // is at least header and trailer long. Always true without limits.
    template <typename Ring>
    [[nodiscard]] bool size_possible(const Ring& ring, std::size_t total) const noexcept {
        if (limits_ == nullptr || limits_->message_id.width == 0U) {
            return true;
        }
        const std::size_t payload = total - format_.header_size - format_.trailer_size;
        return payload_size_possible(limits_->entries, peek_field(ring, limits_->message_id),
                                     payload);
    }

    [[nodiscard]] bool checksum_matches(Span<const std::uint8_t> frame) const noexcept {
        if constexpr (kHasChecksum) {
            const std::size_t payload_end = frame.size() - format_.trailer_size;
            const std::size_t start =
                format_.checksum_covers == ChecksumCoverage::Payload ? format_.header_size : 0U;
            const std::uint64_t expected =
                compute_checksum<Checksum>(frame.subspan(start, payload_end - start));
            const std::uint64_t received =
                load_unsigned(frame.subspan(payload_end + format_.checksum_offset), Checksum::kSize,
                              format_.endian);
            return expected == received;
        } else {
            static_cast<void>(frame);
            return true;
        }
    }

    template <typename Ring> Status reject(Ring& ring, Status status) noexcept {
        const std::size_t dropped = format_.resync ? ring.consume(1U) : ring.consume(ring.size());
        counters_.discarded_bytes.add(dropped);
        return status;
    }

    FrameFormat format_;
    const PayloadLimitTable* limits_ = nullptr;
    FrameCounters counters_;
};

} // namespace wireforge

#endif // WIREFORGE_FRAME_DECODER_HPP
