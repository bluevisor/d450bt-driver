/* Strict subset of CUPS raster. Validate before libcups can allocate based
 * on the header. Single-channel PackBits units are always one byte here. */
#include <cups/raster.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#define MAX_PAGES 100
#define MAX_JOB_BYTES (64u * 1024 * 1024)
#define MAX_WIDTH  868  /* PPD maximum 307 x 1080 points, plus rounding */
#define MAX_HEIGHT 3047

struct raster {
  FILE *input;
  int compressed, swap, legacy;
  unsigned repeats;
  size_t remaining;
};

static int
start_raster(struct raster *r, FILE *input)
{
  uint32_t sync;
  if (fread(&sync, 1, sizeof(sync), input) != sizeof(sync))
    return 0;
  r->input = input;
  r->remaining = MAX_JOB_BYTES;
  r->legacy = sync == CUPS_RASTER_SYNCv1 || sync == CUPS_RASTER_REVSYNCv1;
  r->compressed = sync == CUPS_RASTER_SYNCv2 || sync == CUPS_RASTER_REVSYNCv2;
  r->swap = sync == CUPS_RASTER_REVSYNC || sync == CUPS_RASTER_REVSYNCv1 ||
            sync == CUPS_RASTER_REVSYNCv2;
  return r->legacy || r->compressed || sync == CUPS_RASTER_SYNC ||
         sync == CUPS_RASTER_REVSYNC;
}

static int
geometry(unsigned points, unsigned pixels, unsigned limit)
{
  if (points < 10 || points > limit || !pixels)
    return 0;
  unsigned expected = (points * 203 + 36) / 72;
  return pixels + 3 >= expected && pixels <= expected + 3;
}

/* Return 0 only for clean EOF between pages. Consume only numeric fields. */
static int
next_page(struct raster *r, cups_page_header2_t *h)
{
  size_t size = r->legacy ? sizeof(cups_page_header_t) : sizeof(*h);
  memset(h, 0, sizeof(*h));
  size_t n = fread(h, 1, size, r->input);
  if (!n && feof(r->input) && !ferror(r->input))
    return 0;
  if (n != size)
    return -1;

  if (r->swap)
  {
#define SWAP(field) h->field = __builtin_bswap32(h->field)
    SWAP(PageSize[0]); SWAP(PageSize[1]);
    SWAP(HWResolution[0]); SWAP(HWResolution[1]);
    SWAP(cupsWidth); SWAP(cupsHeight); SWAP(cupsBitsPerColor);
    SWAP(cupsBitsPerPixel); SWAP(cupsBytesPerLine); SWAP(cupsColorSpace);
    SWAP(cupsColorOrder); SWAP(cupsNumColors);
#undef SWAP
  }
  unsigned w = h->cupsWidth, rows = h->cupsHeight, bits = h->cupsBitsPerPixel;
  if (w > MAX_WIDTH || rows > MAX_HEIGHT ||
      !geometry(h->PageSize[0], w, 307) || !geometry(h->PageSize[1], rows, 1080) ||
      h->HWResolution[0] != 203 || h->HWResolution[1] != 203 ||
      h->cupsColorOrder != CUPS_ORDER_CHUNKED ||
      (!r->legacy && h->cupsNumColors != 1) ||
      (h->cupsColorSpace != CUPS_CSPACE_W && h->cupsColorSpace != CUPS_CSPACE_K) ||
      (bits != 1 && bits != 8) || h->cupsBitsPerColor != bits ||
      h->cupsBytesPerLine != (w * bits + 7) / 8 ||
      h->cupsBytesPerLine > r->remaining / rows)
    return -1;
  r->remaining -= (size_t)rows * h->cupsBytesPerLine;
  r->repeats = 0;
  return 1;
}

static int
read_row(struct raster *r, const cups_page_header2_t *h, unsigned y,
         unsigned char *line)
{
  size_t left = h->cupsBytesPerLine;
  FILE *in = r->input;
  if (!r->compressed)
    return fread(line, 1, left, in) == left;
  if (r->repeats)
  {
    r->repeats--;
    return 1;
  }
  int repeats = getc(in);
  if (repeats < 0 || (unsigned)repeats >= h->cupsHeight - y)
    return 0;
  r->repeats = repeats;
  while (left)
  {
    int code = getc(in);
    if (code < 0)
      return 0;
    if (code == 128)
    {
      memset(line, h->cupsColorSpace == CUPS_CSPACE_W ? 255 : 0, left);
      return 1;
    }
    size_t count = code < 128 ? code + 1 : 257 - code;
    if (count > left)
      return 0;
    if (code < 128)
    {
      int value = getc(in);
      if (value < 0)
        return 0;
      memset(line, value, count);
    }
    else if (fread(line, 1, count, in) != count)
      return 0;
    line += count;
    left -= count;
  }
  return 1;
}
