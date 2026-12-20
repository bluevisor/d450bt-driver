CC = cc
CFLAGS = -O2 -Wall -Wextra -Wno-deprecated-declarations
LIBS ?= -lcups -lm
ifeq ($(shell uname -s),Darwin)
ARCHFLAGS = -arch arm64 -arch x86_64
LIBS += -lcupsimage
endif

SAN = -O1 -g -fno-omit-frame-pointer -fsanitize=address,undefined -fno-sanitize-recover=all
SOURCES = src/rastertod450bt.c src/minilzo/minilzo.c
HEADERS = src/raster.h $(wildcard src/minilzo/*.h)
FILTER = build/rastertod450bt

all: $(FILTER)

$(FILTER): $(SOURCES) $(HEADERS)
	mkdir -p build
	$(CC) $(CPPFLAGS) $(CFLAGS) $(ARCHFLAGS) -o $@ $(SOURCES) $(LIBS)

test: all
	python3 -m unittest discover -s tests -v

sanitize:
	mkdir -p build
	$(CC) $(CPPFLAGS) $(CFLAGS) $(SAN) -DLZO_CFG_NO_UNALIGNED=1 -o build/sanitize $(SOURCES) $(LIBS)
	FILTER=build/sanitize python3 -m unittest discover -s tests -v

fuzz:
	mkdir -p build
	$(CC) $(CPPFLAGS) $(CFLAGS) $(SAN) -DSMOKE tests/fuzz.c -o build/fuzz
	PYTHONPATH=tests python3 -c 'from test_driver import raster, sys; sys.stdout.buffer.write(raster())' | build/fuzz
	PYTHONPATH=tests python3 -c 'from test_driver import raster, sys; sys.stdout.buffer.write(raster(sync=b"RaS2", pixels=b"\0\xe5"+bytes(range(28)) + b"\x1a\x80"))' | build/fuzz

analyze:
ifneq ($(findstring clang,$(shell $(CC) --version)),)
	$(CC) $(CPPFLAGS) $(CFLAGS) --analyze -o /dev/null src/rastertod450bt.c
else
	$(CC) $(CPPFLAGS) $(CFLAGS) -fanalyzer -c -o /dev/null src/rastertod450bt.c
endif

clean:
	rm -rf build

.PHONY: all test sanitize analyze fuzz clean
