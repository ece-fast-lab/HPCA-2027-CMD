OUT ?= $(abspath ../../../build/cmdp)
# Match the measured fpga_test Release build. -Ofast alone can reassociate
# the AVX-512 horizontal sum and change the ordering of close neighbors.
CXXFLAGS := -std=gnu++17 -O3 -march=native -fpic -fopenmp -pthread -I. -I.. -Imerci_perf_eval
HNSW := $(wildcard hnswlib/*.h) util.hpp
MERCI := $(wildcard merci_perf_eval/*.h) util.hpp
.PHONY: all test
all: $(OUT)/cmdp_apps

$(OUT):
	mkdir -p $@

$(OUT)/flush.o: ../flush.c | $(OUT)
	$(MAKE) -C .. OUT="$(OUT)" $@

$(OUT)/cmdp_apps: Makefile application.cpp team.hpp packet.cpp ../cmdp_hw.cpp ../cmdp_hw.hpp $(HNSW) $(MERCI) $(OUT)/flush.o | $(OUT)
	$(CXX) $(CXXFLAGS) -DNDEBUG application.cpp packet.cpp ../cmdp_hw.cpp $(OUT)/flush.o -lnuma -o $@

$(OUT)/hnsw_hint_test: tests/hnsw_hint_test.cpp Makefile $(HNSW) | $(OUT)
	$(CXX) $(CXXFLAGS) $< -o $@

$(OUT)/merci_hint_test: tests/merci_hint_test.cpp Makefile $(MERCI) | $(OUT)
	$(CXX) $(CXXFLAGS) $< -o $@

$(OUT)/team_test: tests/team_test.cpp team.hpp Makefile $(HNSW) $(MERCI) | $(OUT)
	$(CXX) $(CXXFLAGS) $< -o $@

test: all $(OUT)/hnsw_hint_test $(OUT)/merci_hint_test $(OUT)/team_test
	$(OUT)/hnsw_hint_test
	$(OUT)/merci_hint_test
	$(OUT)/team_test
