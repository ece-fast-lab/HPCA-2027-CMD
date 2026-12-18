OUT ?= ../../build/cmdp
CXXFLAGS := -Ofast -march=native -std=c++17 -pthread -Wall -Wextra -Werror
.PHONY: all test
all: $(OUT)/cmdp_bench $(OUT)/libcmdp_flush.so

$(OUT):
	mkdir -p $@

$(OUT)/flush.o: flush.c | $(OUT)
	$(CC) -O2 -fPIC -Wall -Wextra -Werror -c $< -o $@

$(OUT)/libcmdp_flush.so: $(OUT)/flush.o
	$(CC) -shared $< -o $@

$(OUT)/cmdp_bench: benchmark.cpp cmdp_hw.cpp cmdp_hw.hpp $(OUT)/flush.o | $(OUT)
	$(CXX) $(CXXFLAGS) benchmark.cpp cmdp_hw.cpp $(OUT)/flush.o -o $@

test: all
	$(OUT)/cmdp_bench --self-test
