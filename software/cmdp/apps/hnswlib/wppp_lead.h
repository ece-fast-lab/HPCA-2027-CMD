#pragma once

#include <algorithm>
#include <array>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <vector>

namespace hnswlib {

// Raw index 0 holds the header and indices 1 through degree hold neighbors.
inline bool wppp_full_packet(size_t first, size_t degree) { return first + 7 <= degree; }

// Configure before starting the team. A zero cap keeps the original
// whole-list sender. The 4T window starts at neighbor 16, skipping slot 0.
struct WpppBurst {
	size_t first = 0, cap = 0;

	template<typename Emit>
	void send(size_t degree, Emit emit) const {
		const size_t end = cap ? std::min(degree, first + 8 * cap - 1) : degree;
		for (size_t slot = first; wppp_full_packet(slot, end); slot += 8)
			emit(slot);
	}
};

// One counter block per worker. No sharing of cache lines or atomics.
struct alignas(64) WpppBurstStats {
	uint64_t sent = 0;
	std::array<uint64_t, 129> lengths{};
};

// The CPU owns its visited tags. This cursor only remembers distinct IDs it has
// seen ahead of the CPU. The mirrored ring makes the membership check contiguous.
class WpppLeadWindow {
	static constexpr size_t capacity = 16;
	std::array<int, 2 * capacity> ahead_;
	size_t head_ = 0, count_ = 0, cursor_ = 0, packet_ = 0;

public:
	template<typename Visited, typename Emit>
	void advance(const int* ids, size_t degree, size_t lead, Visited visited, Emit emit) {
		while (waiting(degree)) {
			while (cursor_ + 1 < packet_) {
				const int id = ids[cursor_];
				const int* begin = ahead_.data() + head_;
				if (!visited(id) && std::find(begin, begin + count_, id) == begin + count_) {
					if (count_ == lead) return;
					const size_t slot = (head_ + count_) % capacity;
					ahead_[slot] = ahead_[slot + capacity] = id;
					++count_;
				}
				++cursor_;
			}
			emit(packet_);
			packet_ += 8;
		}
	}

	bool waiting(size_t degree) const { return wppp_full_packet(packet_, degree); }

	void scored() {
		// advance() can pause with unsent packets only when this ring is full to the requested lead.
		head_ = (head_ + 1) % capacity;
		--count_;
	}
};

// Sampled queries retain one row per packet, including packets whose lanes
// were all skipped by the CPU. File writes happen after the measured queries.
class WpppHintTrace {
	using Clock = std::chrono::steady_clock;
	struct Packet {
		size_t query, list, first, at_send = 0;
		int at_use = -1;
		Clock::time_point sent;
		int64_t gap_ns = -1;
	};
	std::vector<Packet> packets_;
	size_t query_ = 0, list_ = 0, base_ = 0;
public:
	void query(size_t index) { query_ = index; list_ = 0; }
	void list(size_t degree) {
		base_ = packets_.size();
		for (size_t first = 0; wppp_full_packet(first, degree); first += 8)
			packets_.push_back({query_, list_, first});
		++list_;
	}
	void sent(size_t first, size_t scored) {
		auto& row = packets_[base_ + first / 8];
		row.sent = Clock::now();
		row.at_send = scored;
	}
	void use(size_t raw_slot, size_t scored) {
		const size_t packet = base_ + raw_slot / 8;
		if (packet >= packets_.size()) return;
		auto& row = packets_[packet];
		if (row.at_use >= 0) return;
		row.gap_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - row.sent).count();
		row.at_use = static_cast<int>(scored);
	}
	bool write(const char* path) const {
		auto* out = std::fopen(path, "wx");
		if (!out) return false;
		bool ok = std::fputs("query\tlist\tfirst_slot\tscores_at_send\tscores_at_first_use\tgap_ns\n", out) >= 0;
		for (const auto& row : packets_) {
			if (!ok) break;
			ok = std::fprintf(out, "%zu\t%zu\t%zu\t%zu\t%d\t%lld\n", row.query, row.list, row.first,
			                  row.at_send, row.at_use, static_cast<long long>(row.gap_ns)) >= 0;
		}
		return std::fclose(out) == 0 && ok;
	}
};
}
