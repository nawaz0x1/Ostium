CC ?= cc
CFLAGS ?= -O2 -g -std=gnu11 -Wall -Wextra -Wno-unused-parameter -pthread -Isrc
LDFLAGS ?=
LIBS = -lpthread -ldl -lm

SRCS = src/main.c src/util.c src/json.c src/sha256.c src/state.c src/upstream.c \
       src/server.c src/gateway.c src/admin.c src/anthropic.c
OBJS = $(SRCS:src/%.c=build/%.o)

all: ostium

build:
	@mkdir -p build

build/web_assets.h: web/index.html tools/embed.py | build
	python3 tools/embed.py web/index.html build/web_assets.h

build/%.o: src/%.c | build
	$(CC) $(CFLAGS) -Ibuild -c $< -o $@

# gateway.c includes web_assets.h
build/gateway.o: build/web_assets.h

ostium: $(OBJS)
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ $(OBJS) $(LIBS)

test: ostium
	python3 tests/smoke_test.py

clean:
	rm -rf build ostium

.PHONY: all clean test
