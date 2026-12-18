OUT ?= ../../../build/cmdc
CC ?= cc
CFLAGS ?= -O2 -g
CFLAGS += -std=gnu11 -Wall -Wextra -Werror -pthread
LDLIBS += -pthread
.PHONY: all clean
PROGRAMS := $(addprefix $(OUT)/,m5_migration_check m5_observe type2_page_copy)
all: $(PROGRAMS)
$(OUT):
	mkdir -p "$@"
$(OUT)/m5_migration_check: m5_migration_check.c | $(OUT)
	$(CC) $(CPPFLAGS) $(CFLAGS) $< $(LDFLAGS) $(LDLIBS) -o $@
$(OUT)/m5_observe: m5_observe.c | $(OUT)
	$(CC) $(CPPFLAGS) $(CFLAGS) $< $(LDFLAGS) $(LDLIBS) -o $@
$(OUT)/type2_page_copy: type2_page_copy.c | $(OUT)
	$(CC) $(CPPFLAGS) $(CFLAGS) $< $(LDFLAGS) -o $@
clean:
	rm -f $(PROGRAMS)
