// Exercise the production search path with a capture in place of the doorbell store.
#include <algorithm>
#include <array>
#include <cstring>
#include <iostream>
#include <numeric>
#include <stdexcept>
#include <vector>
#include <x86intrin.h>
#include "hnswlib/hnswlib.h"

using Graph = hnswlib::HierarchicalNSW<float>;
using Message = std::array<uint64_t, 8>;
static std::vector<Message> messages;
alignas(64) static uint64_t door[8];

void ntst_addr(uint64_t* content, uint64_t* destination)
{
	if (destination != door) throw std::runtime_error("unexpected doorbell address");
	Message copy;
	std::memcpy(copy.data(), content, sizeof(copy));
	messages.push_back(copy);
}

static void require(bool condition, const char* why)
{
	if (!condition) throw std::runtime_error(why);
}

static void check_search(size_t dimension, size_t degree, bool repeat_ids, bool flagged_header = false)
{
	hnswlib::L2Space space(dimension);
	Graph graph(&space, degree + 1, 64, 100, 9127);
	for (size_t id = 0; id <= degree; ++id) {
		std::vector<float> value(dimension, float(id));
		graph.addPoint(value.data(), 1000 + id);
	}
	graph.maxlevel_ = 0;
	graph.enterpoint_node_ = 0;
	auto* links = graph.get_linklist0(0);
	graph.setListCount(links, degree);
	if (flagged_header) links[0] |= 0x01000000;
	require(graph.getListCount(links) == degree && (links[0] & 0xffff) == degree,
	        "neighbor count changed while setting header flags");
	std::iota(links + 1, links + degree + 1, 1);
	if (repeat_ids) {
		links[9] = 0;
		links[10] = links[2];
		links[11] = links[2];
	}
	for (size_t id = 1; id <= degree; ++id) graph.setListCount(graph.get_linklist0(id), 0);
	const uint64_t base_page = reinterpret_cast<uintptr_t>(graph.data_level0_memory_) & ~uint64_t{4095};
	const uint64_t offset = base_page - UINT64_C(0x8200000000);
	std::vector<float> query(dimension, 0.0f);
	const auto baseline = graph.searchKnnOpt(query.data(), 5, false, false, door, offset);

	std::vector<Message> expected;
	const uint64_t count = dimension == 128 ? 9 : 17;
	const size_t packets = (degree + 1) / 8;
	for (size_t group = 0; group < packets; ++group) {
		Message packet{};
		for (size_t lane = 0; lane < packet.size(); ++lane) {
			const auto id = links[group * packet.size() + lane];
			if (group == 0 && lane == 0 && flagged_header) continue;
			const auto va = reinterpret_cast<uintptr_t>(graph.getDataByInternalId(id));
			packet[lane] = ((va & ~uint64_t{63}) << 16) | count;
		}
		expected.push_back(packet);
	}

	const std::pair<bool, size_t> modes[] = {{false, 0}, {false, 4}, {false, 8}, {false, 16}, {true, 0}};
	for (const auto& [sw_prefetch, lead] : modes) {
		graph.set_wppp_lead(lead);
		messages.clear();
		auto actual = graph.searchKnnOpt(query.data(), 5, sw_prefetch, true, door, offset);
		auto reference = baseline;
		require(reference.size() == 5 && actual.size() == reference.size(), "unexpected result size");
		while (!actual.empty()) {
			require(actual.top() == reference.top(), "ranked labels or distances changed");
			actual.pop();
			reference.pop();
		}
		require(messages.size() >= expected.size(), "lost a full packet");
		require(std::equal(expected.begin(), expected.end(), messages.begin()), "header, VA, span or order");
		if (!sw_prefetch) require(messages.size() == expected.size(), "unexpected WPPP-only packet");
		if (sw_prefetch) require(messages.size() > expected.size(), "missing next-candidate packet");
		// The combined mode also hints the next candidate, one vector per packet.
		for (size_t i = expected.size(); i < messages.size(); ++i) {
			const auto& msg = messages[i];
			require(std::all_of(msg.begin() + 1, msg.end(), [](auto x) { return x == 0; }), "candidate padding");
			bool found = false;
			for (size_t id = 0; id <= degree; ++id) {
				uint64_t va = reinterpret_cast<uintptr_t>(graph.getDataByInternalId(id)) & ~uint64_t{63};
				if (msg[0] == ((va << 16) | count)) found = true;
			}
			require(found, "candidate address or length");
		}
	}
	for (size_t lead : {0, 8}) {
		hnswlib::WpppHintTrace trace;
		graph.set_wppp_lead(lead);
		graph.wppp_trace = &trace;
		messages.clear();
		graph.searchKnnOpt(query.data(), 5, false, true, door, offset);
		require(messages == expected, "tracing changed legacy packet selection");
		graph.wppp_trace = nullptr;
	}
	if (dimension == 128) {
		// Raw slot 0 is the header. Only complete groups 16–23, 24–31,
		// and 32–39 can be present in the tuned four-worker stream.
		std::array<hnswlib::WpppBurstStats, 4> stats{};
		graph.set_wppp_lead(0);
		graph.wppp_stats = &stats;
		graph.wppp_burst = {16, 3};
		messages.clear();
		auto actual = graph.searchKnnOpt(query.data(), 5, false, true, door, offset);
		auto reference = baseline;
		require(reference.size() == actual.size(), "tuned result size");
		while (!actual.empty()) {
			require(actual.top() == reference.top(), "tuned answer changed");
			actual.pop();
			reference.pop();
		}
		size_t count = 0;
		for (size_t last : {23, 31, 39}) {
			if (degree < last) break;
			require(messages.size() > count && messages[count] == expected.at(last/8),
			        "wrong 4T neighbor positions, addresses or line count");
			++count;
		}
		require(messages.size() == count && stats[0].sent == count &&
		        stats[0].lengths[degree] == 1, "wrong 4T packet or histogram count");
	}
}

static void check_schedule()
{
	std::mt19937 random(47);
	for (size_t degree : {0, 7, 8, 9, 16, 17, 32, 63, 128, 257}) {
		for (size_t lead : {4, 8, 16}) {
			for (int trial = 0; trial < 40; ++trial) {
				std::vector<int> ids(degree);
				std::vector<bool> visited(300);
				for (size_t i = 0; i < degree; ++i) {
					ids[i] = trial == 0 ? i : trial == 1 ? 0 : random() % 150;
					if (trial > 1 && random() % 3 == 0) visited[ids[i]] = true;
				}
				auto expected_visited = visited;
				std::vector<std::pair<size_t, size_t>> expected, actual;
				size_t scored = 0;
				if (degree >= 7) expected.emplace_back(0, 0);
				for (size_t i = 0; i < degree; ++i) {
					const size_t raw = i + 1;
					if (raw % 8 == 0 && raw / 8 < (degree + 1) / 8)
						expected.emplace_back(raw, scored > lead ? scored - lead : 0);
					if (!expected_visited[ids[i]]) {
						expected_visited[ids[i]] = true;
						++scored;
					}
				}
				scored = 0;
				hnswlib::WpppLeadWindow window;
				auto advance = [&] {
					window.advance(ids.data(), degree, lead, [&](int id) { return visited[id]; },
					               [&](size_t first) { actual.emplace_back(first, scored); });
				};
				advance();
				for (int id : ids) {
					if (visited[id]) continue;
					visited[id] = true;
					++scored;
					if (window.waiting(degree)) {
						window.scored();
						advance();
					}
				}
				require(actual == expected, "wrong packet order or lead in scored neighbors");
			}
		}
	}
}

int main()
{
	check_schedule();
	constexpr uint64_t limit = uint64_t{1} << 48;
	require(!wppp_hint_word(0, 1) && !wppp_hint_word(1, 1) && !wppp_hint_word(64, 0) &&
	        !wppp_hint_word(64, 65536) && !wppp_hint_word(limit - 64, 2), "invalid hint accepted");
	require(wppp_hint_word(limit - 64, 1) == (((limit - 64) << 16) | 1), "last valid line");
	for (size_t dim : {128, 256}) {
		for (size_t degree : {5, 6, 7, 8, 9, 12, 14, 15, 16, 23, 24, 30, 31, 32, 47, 48, 64}) {
			check_search(dim, degree, false);
		}
		check_search(dim, 32, true);
		check_search(dim, 15, true, true);
	}
	for (size_t d : {22, 25, 33, 38, 39, 40, 63, 96, 128}) check_search(128, d, true, true);
	std::cout << "PASS: legacy full packets, d128/d256 spans, flagged headers and 1200 scored-lead schedules\n";
}
