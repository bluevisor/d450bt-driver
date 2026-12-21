/*
 * rastertod450bt - CUPS raster filter for the D450BT thermal label printer.
 *
 * Converts CUPS raster pages (8-bit grayscale, 203 dpi) into TSPL, the
 * command language the D450BT firmware speaks. Replaces the vendor's
 * x86_64-only "rastertolabeltspl" filter with a native universal binary.
 *
 * Everything here mirrors what the vendor filter emits for its Bluetooth
 * models (cupsModelNumber 1xx), verified by disassembly and byte-diffing
 * output on identical raster input:
 *
 *   SIZE <w> mm,<h> mm            (integer mm, rounded)
 *   REFERENCE 0,0
 *   DIRECTION 0,0
 *   GAP <g>.0 mm,<o> mm           (or BLINE / GAP 0 mm,0 mm)
 *   SET TEAR ON
 *   OFFSET 0 mm
 *   DENSITY <n>                   (only when Darkness is set)
 *   SPEED <n>
 *   CLS
 *   BITMAP 0,0,<row bytes>,<rows>,4,<blocks>
 *   PRINT 1,<copies>
 *
 * BITMAP mode 4: the 1bpp bitmap (bit 0 = black) is split into 4096-byte
 * chunks, each compressed with LZO1X-1 and framed as
 *   <u32le compressed length><compressed bytes>
 * with a final u32le 0 terminator. The printer's Bluetooth link silently
 * drops large uncompressed BITMAPs, so mode 4 is required over bluetooth://.
 *
 * Pacing (vendor "SendNowAndRead"): the framed stream is written in
 * 32-byte slices; after each slice the filter flushes stdout and issues a
 * CUPS_SC_CMD_DRAIN_OUTPUT side-channel request (50 ms timeout) so the
 * backend confirms delivery before more data is queued. That is real flow
 * control when the backend implements it, and degrades to time-based
 * pacing (50 ms/slice) when it does not. The experimental WCZ Bluetooth
 * queue defaults to one checked stream write without per-slice drains.
 *
 * Rendering (vendor "ColorOption"):
 *   None          global threshold: black iff gray <= black_levels[BlackLevel-1]
 *   GrayScale     gray >= 246 -> white, gray < gray_levels[Degree-1] -> black,
 *                 else Bayer 8x8 ordered dither (black iff gray <= 4*cell)
 *   FloydSteinberg  our extension; best quality, but the noisy output
 *                 compresses poorly - avoid for large labels
 */

#include <cups/cups.h>
#include <cups/ppd.h>
#include <stddef.h>
#include <poll.h>
#include <cups/sidechannel.h>
#include <fcntl.h>
#include <math.h>
#include <stdarg.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <errno.h>
#include <strings.h>
#include "raster.h"
#include <unistd.h>

#include "minilzo/minilzo.h"

#define EOL "\r\n"

#define LZO_CHUNK 4096
/* Worst-case LZO1X output for a 4096-byte input, per LZO docs. */
#define LZO_CHUNK_MAX (LZO_CHUNK + LZO_CHUNK / 16 + 64 + 3)

#define PACE_SLICE   32
#define PACE_US      50000
#define WCZ_SLICE    128
#define WCZ_US       20000

/* Standard Bayer 8x8 index matrix, exactly as embedded in the vendor filter.
 * Threshold = 4 * cell (0..252). */
static const unsigned char bayer8[8][8] = {
  {  0, 32,  8, 40,  2, 34, 10, 42 },
  { 48, 16, 56, 24, 50, 18, 58, 26 },
  { 12, 44,  4, 36, 14, 46,  6, 38 },
  { 60, 28, 52, 20, 62, 30, 54, 22 },
  {  3, 35, 11, 43,  1, 33,  9, 41 },
  { 51, 19, 59, 27, 49, 17, 57, 25 },
  { 15, 47,  7, 39, 13, 45,  5, 37 },
  { 63, 31, 55, 23, 61, 29, 53, 21 },
};

/* Vendor blacklevellist / graylevellist (1-based UI index). */
static const int black_levels[8] = { 192, 160, 144, 128, 112, 96, 64, 0 };
static const int gray_levels[7]  = { 192, 160, 144, 128, 96, 64, 16 };

enum render_mode { RENDER_THRESHOLD, RENDER_BAYER, RENDER_FS };

static volatile sig_atomic_t job_canceled = 0;

static void
cancel_job(int sig)
{
  (void)sig;
  job_canceled = 1;
}

static int failed, side_channel, back_channel;

static void
emit(const char *fmt, ...)
{
  if (failed || job_canceled)
    return;
  char line[128];
  va_list ap;
  va_start(ap, fmt);
  int n = vsnprintf(line, sizeof(line), fmt, ap);
  va_end(ap);
  if (n < 0 || (size_t)n >= sizeof(line) || job_canceled ||
      fwrite(line, 1, n, stdout) != (size_t)n || fflush(stdout) || ferror(stdout))
    failed = 1;
}

#define cmd(format, ...) emit(format EOL, ##__VA_ARGS__)

static void
paced_send(const unsigned char *buf, size_t len, unsigned drain_stats[8],
           int fast)
{
  const size_t slice = fast ? WCZ_SLICE : PACE_SLICE;
  const unsigned delay = fast ? WCZ_US : PACE_US;
  fprintf(stderr, "DEBUG: pacing %zu bytes, %u ms per drain, %zu slices\n",
          slice, delay / 1000, (len + slice - 1) / slice);
  for (size_t off = 0; off < len && !job_canceled && !failed; off += slice)
  {
    size_t n = len - off < slice ? len - off : slice;
    if (fwrite(buf + off, 1, n, stdout) != n || fflush(stdout) || ferror(stdout))
    {
      failed = 1;
      return;
    }
    if (!side_channel)
    {
      if (getenv("DEVICE_URI"))
        usleep(delay);
      continue;
    }
    char data[1];
    int length = 0;
    cups_sc_status_t st = cupsSideChannelDoRequest(CUPS_SC_CMD_DRAIN_OUTPUT,
                                                   data, &length, delay / 1e6);
    if ((unsigned)st < 8)
      drain_stats[st]++;
    if (st == CUPS_SC_STATUS_NOT_IMPLEMENTED)
    {
      usleep(delay);
      side_channel = 0;
    }
    else if (st != CUPS_SC_STATUS_OK && st != CUPS_SC_STATUS_TIMEOUT)
      failed = 1;
  }
}

/* Compress the bitmap into a malloc'd framed mode-4 stream (vendor
 * compressBitmap): [u32le clen][data]... terminated by u32le 0. */
static unsigned char *
compress_bitmap(const unsigned char *bitmap, size_t len, size_t *stream_len,
                size_t *max_block, unsigned *blocks)
{
  static _Alignas(max_align_t) unsigned char workmem[LZO1X_1_MEM_COMPRESS];
  size_t         nchunks = len / LZO_CHUNK + (len % LZO_CHUNK != 0);
  if (!len || nchunks > (SIZE_MAX - 4) / (4 + LZO_CHUNK_MAX))
    return NULL;
  unsigned char *stream = malloc(nchunks * (4 + LZO_CHUNK_MAX) + 4);
  size_t         pos = 0;

  *max_block = 0;
  *blocks = 0;

  if (!stream)
    return (NULL);

  for (size_t off = 0; off < len; off += LZO_CHUNK)
  {
    size_t   in_len = len - off < LZO_CHUNK ? len - off : LZO_CHUNK;
    lzo_uint out_len = LZO_CHUNK_MAX;

    if (lzo1x_1_compress(bitmap + off, in_len, stream + pos + 4, &out_len,
                         workmem) != LZO_E_OK || out_len > LZO_CHUNK_MAX)
    {
      free(stream);
      return (NULL);
    }

    stream[pos + 0] = (unsigned char)(out_len & 0xFF);
    stream[pos + 1] = (unsigned char)((out_len >> 8) & 0xFF);
    stream[pos + 2] = (unsigned char)((out_len >> 16) & 0xFF);
    stream[pos + 3] = (unsigned char)((out_len >> 24) & 0xFF);
    pos += 4 + out_len;

    if (out_len > *max_block)
      *max_block = out_len;
    (*blocks)++;
  }

  memset(stream + pos, 0, 4);
  pos += 4;

  *stream_len = pos;
  return (stream);
}

static int
number(const char *value, int low, int high)
{
  char *end;
  if (!value || *value < '0' || *value > '9')
    return -1;
  errno = 0;
  long n = strtol(value, &end, 10);
  return errno || *end || n < low || n > high ? -1 : (int)n;
}

static const char *
str_option(const char *name, int num_options, cups_option_t *options,
           ppd_file_t *ppd, const char *dflt)
{
  const char   *value = cupsGetOption(name, num_options, options);
  ppd_choice_t *choice;

  if (!value && ppd && (choice = ppdFindMarkedChoice(ppd, name)) != NULL)
    value = choice->choice;

  return (value ? value : dflt);
}

static double
now_seconds(void)
{
  struct timespec ts;
  if (clock_gettime(CLOCK_MONOTONIC, &ts))
  {
    failed = 1;
    return 0;
  }
  return ts.tv_sec + ts.tv_nsec / 1e9;
}

/* Keep a sliding window across reads. A rejection overrides DONE in the
 * same response. ACK alone does not establish physical completion. */
static int
wait_printer_done(int seconds, int optional, int passive)
{
  /* WCZ may print successfully without a status service. Give immediate
   * errors a chance to arrive. Any non-ACK data restores strict handling. */
  double start = now_seconds();
  double deadline = start + seconds;
  double grace = fmin(deadline, start + 2);
  int ack = 0, other_bytes = 0;
  if (!back_channel)
    goto unconfirmed;
  unsigned char window[5] = {0};
  /* Direct WCZ listens for unsolicited status without querying the printer. */
  double next_query = passive ? deadline : 0;
  /* Bound even a backend continuously sending garbage. */
  for (int polls = 0; polls < 64 * seconds && !failed && !job_canceled; polls++)
  {
    double now = now_seconds();
    double limit = optional && !other_bytes ? grace : deadline;
    if (now >= limit)
      goto unconfirmed;
    if (!passive && now >= next_query)
    {
      cmd("SSSGETPRINTING");
      next_query = now + 1;
    }
    if (failed || job_canceled)
      break;
    /* Some CUPS versions read even when select times out. Poll the
     * dedicated CUPS back-channel pipe directly before reading. */
    struct pollfd channel = {3, POLLIN, 0};
    int ms = (int)ceil((fmin(next_query, limit) - now) * 1000);
    int ready = poll(&channel, 1, ms);
    if (!ready || (ready < 0 && errno == EINTR))
      continue;
    if (ready < 0 || (channel.revents & (POLLERR | POLLNVAL)))
      return 0;
    if (!(channel.revents & POLLIN))
      goto unconfirmed;
    unsigned char buf[64];
    ssize_t n = read(channel.fd, buf, sizeof(buf));
    if (n < 0)
      return 0;
    if (!n)
      goto unconfirmed;
    int done = 0;
    for (ssize_t i = 0; i < n; i++)
    {
      memmove(window, window + 1, 4);
      window[4] = buf[i];
      if (!memcmp(window + 2, "\x7e\x00\x7e", 3))
      {
        fputs("ERROR: Printer rejected job\n", stderr);
        return 0;
      }
      if (buf[i] != '\r' && buf[i] != '\n')
        other_bytes++;
      if (!memcmp(window + 2, "\x7e\x01\x7e", 3))
      {
        fputs("DEBUG: Printer ACK\n", stderr);
        ack = 1;
        /* Only a complete ACK by itself permits the short grace period. */
        if (other_bytes == 3)
          other_bytes = 0;
      }
      if (!memcmp(window, ":DONE", 5))
        done = 1;
    }
    if (done)
      return 1;
  }
  return 0;  /* Poll limit or cancellation. */

unconfirmed:
  if (!optional || failed || job_canceled || other_bytes)
    return 0;
  fprintf(stderr, "INFO: WCZ page sent (%s). Physical completion unknown.\n",
          ack ? "ACK only" : "no status");
  return 1;
}

int
main(int argc, char *argv[])
{
  cups_page_header2_t header;
  struct raster raster;
  int page = 0, status = 1;
  unsigned drain_stats[8] = {0};
  cups_option_t *options = NULL;
  FILE *job_file = NULL;  /* Only the optional file is owned by this filter. */
  struct sigaction action = {0};
  action.sa_handler = cancel_job;
  sigemptyset(&action.sa_mask);
  if (sigaction(SIGTERM, &action, NULL) || sigaction(SIGINT, &action, NULL))
    return 1;
  signal(SIGPIPE, SIG_IGN);
  if (setvbuf(stdout, NULL, _IONBF, 0))
    return 1;
  side_channel = fcntl(CUPS_SC_FD, F_GETFD) >= 0;
  back_channel = fcntl(3, F_GETFD) >= 0;
  if (argc < 6 || argc > 7 || strlen(argv[5]) > 16384)
    return 1;
  int copies = number(argv[4], 1, 99);
  int num_options = cupsParseOptions(argv[5], 0, &options);
  const char *path = getenv("PPD");
  ppd_file_t *ppd = path ? ppdOpenFile(path) : NULL;
  if (path && !ppd)
    goto cleanup;
  if (ppd)
    ppdMarkDefaults(ppd);

#define OPT(key, fallback) str_option(key, num_options, options, ppd, fallback)
  const char *darkness = OPT("Darkness", "PrinterDefault");
  int density = !strcasecmp(darkness, "PrinterDefault") ||
                !strcasecmp(darkness, "Default") ? 0 : number(darkness, 1, 15);
  int speed = number(OPT("zePrintRate", "4"), 2, 6);
  int gap_mm = number(OPT("GapHeight", "3"), 2, 6);
  int gap_off = number(OPT("GapOffset", "0"), 0, 3);
  int gray_idx = number(OPT("DegreeOfGrayRecognition", "4"), 1, 7);
  int black_idx = number(OPT("BlackLevel", "2"), 1, 8);
  int rotate = number(OPT("Rotate", "0"), 0, 180);
  int wait_secs = number(OPT("WaitForCompletion", "60"), 0, 180);
  /* PRINTER is set by the scheduler, not a job option. Never infer WCZ
   * from a Bluetooth URI alone. Some CUPS versions omit DEVICE_URI. */
  const char *printer = getenv("PRINTER");
  const char *uri = getenv("DEVICE_URI");
  int wcz = printer && !strcmp(printer, "WCZ245BT-experimental") &&
            (!uri || !strncmp(uri, "bluetooth://", 12));
  const char *profile = wcz ? OPT("WCZMode", "Direct") : "Strict";
  int fast = !strcasecmp(profile, "Fast");
  int direct = !strcasecmp(profile, "Direct");
  int optional = direct || fast || !strcasecmp(profile, "Standard");
  const char *tracking = OPT("zeMediaTracking", "Web");
  const char *coloropt = OPT("ColorOption", "GrayScale");
  const char *requested = cupsGetOption("copies", num_options, options);
  if ((requested && number(requested, 1, 99) < 1) ||
      copies < 1 || density < 0 || speed < 0 || gap_mm < 0 || gap_off < 0 ||
      gray_idx < 1 || black_idx < 1 || (rotate != 0 && rotate != 180) ||
      wait_secs < 0 || (wait_secs && !back_channel && !optional) ||
      (!optional && strcasecmp(profile, "Strict")) ||
      (strcasecmp(tracking, "Web") && strcasecmp(tracking, "Gap") &&
       strcasecmp(tracking, "Continuous") && strcasecmp(tracking, "Mark") &&
       strcasecmp(tracking, "BLine")) ||
      (strcasecmp(coloropt, "GrayScale") && strcasecmp(coloropt, "None") &&
       strcasecmp(coloropt, "FloydSteinberg")))
  {
    fputs("ERROR: Invalid options or missing requested back channel\n", stderr);
    goto cleanup;
  }
  if (argc == 7)
  {
    job_file = fopen(argv[6], "rb");
    if (!job_file)
      goto cleanup;
  }
  if (lzo_init() != LZO_E_OK || !start_raster(&raster, job_file ? job_file : stdin))
    goto cleanup;

  while (!job_canceled && !failed)
  {
    int result = next_page(&raster, &header);
    if (result == 0 && page)
    {
      status = 0;
      break;
    }
    if (result != 1 || ++page > MAX_PAGES)
      goto cleanup;
    fprintf(stderr, "PAGE: %d %d\n", page, copies);
    double width_mm = header.PageSize[0] * 25.4 / 72.0;
    double height_mm = header.PageSize[1] * 25.4 / 72.0;

    enum render_mode mode;
    if (!strcasecmp(coloropt, "GrayScale"))
      mode = RENDER_BAYER;
    else if (!strcasecmp(coloropt, "FloydSteinberg"))
      mode = RENDER_FS;
    else
      mode = RENDER_THRESHOLD;

    int gray_floor = gray_levels[gray_idx - 1];
    int black_thr  = black_levels[black_idx - 1];

    unsigned width      = header.cupsWidth;
    unsigned height     = header.cupsHeight;
    unsigned row_bytes  = (width + 7) / 8;
    if (height > SIZE_MAX / row_bytes)
      goto cleanup;
    /* Width is bounded by MAX_WIDTH before additions or allocation. */
    size_t bitmap_size = (size_t)row_bytes * height;

    unsigned char *line   = malloc(header.cupsBytesPerLine);
    unsigned char *bitmap = malloc(bitmap_size);
    /* Floyd-Steinberg error rows (signed, one extra slot each side) */
    int *err_cur  = calloc(width + 2, sizeof(int));
    int *err_next = calloc(width + 2, sizeof(int));

    if (!line || !bitmap || !err_cur || !err_next)
    {
      fputs("ERROR: Out of memory\n", stderr);
      failed = 1;
      goto release;
    }

    /* TSPL bitmap: bit 1 = blank, bit 0 = black. Start all blank. */
    memset(bitmap, 0xFF, bitmap_size);

    for (unsigned y = 0; y < height; y++)
    {
      if (job_canceled || !read_row(&raster, &header, y, line))
      {
        failed = 1;
        goto release;
      }

      memset(err_next, 0, (width + 2) * sizeof(int));

      for (unsigned x = 0; x < width; x++)
      {
        /* 8-bit gray, 255 = white. 1-bit input is expanded below. */
        int gray;
        int black;

        if (header.cupsBitsPerPixel == 1)
          gray = (line[x >> 3] & (0x80 >> (x & 7))) ? 255 : 0;
        else
          gray = line[x];
        if (header.cupsColorSpace == CUPS_CSPACE_K)
          gray = 255 - gray;

        switch (mode)
        {
          case RENDER_BAYER:
          {
            /* Vendor GrayScale: clamp, then Bayer 8x8 (threshold 4*cell). */
            int v = gray >= 246 ? 255 : (gray < gray_floor ? 0 : gray);
            black = v <= 4 * bayer8[y & 7][x & 7];
            break;
          }

          case RENDER_THRESHOLD:
            black = gray <= black_thr;
            break;

          default:  /* RENDER_FS */
          {
            gray += err_cur[x + 1];
            black = gray < 128;
            int err = gray - (black ? 0 : 255);

            /* 7/16 right, 3/16 down-left, 5/16 down, 1/16 down-right */
            err_cur[x + 2]  += err * 7 / 16;
            err_next[x]     += err * 3 / 16;
            err_next[x + 1] += err * 5 / 16;
            err_next[x + 2] += err / 16;
            break;
          }
        }

        if (black)
        {
          unsigned ox = rotate ? width - 1 - x : x;
          unsigned oy = rotate ? height - 1 - y : y;

          bitmap[(size_t)oy * row_bytes + (ox >> 3)] &= ~(0x80 >> (ox & 7));
        }
      }

      int *tmp = err_cur;
      err_cur = err_next;
      err_next = tmp;
    }

    if (!job_canceled)
    {
      size_t         stream_len = 0, max_block = 0;
      unsigned       blocks = 0;
      unsigned char *stream = compress_bitmap(bitmap,
                                              bitmap_size,
                                              &stream_len, &max_block,
                                              &blocks);

      if (!stream)
      {
        fputs("ERROR: LZO compression failed\n", stderr);
        failed = 1;
        goto release;
      }

      /* Header commands: vendor order and formats, byte-exact. */
      cmd("SIZE %ld mm,%ld mm", lround(width_mm), lround(height_mm));
      cmd("REFERENCE 0,0");
      cmd("DIRECTION 0,0");

      if (!strcasecmp(tracking, "Continuous"))
        cmd("GAP 0 mm,0 mm");
      else if (!strcasecmp(tracking, "Mark") || !strcasecmp(tracking, "BLine"))
        cmd("BLINE %d mm,%d mm", gap_mm, gap_off);
      else  /* Web / Gap */
        cmd("GAP %d.0 mm,%.1f mm", gap_mm, (double)gap_off);

      cmd("SET TEAR ON");
      cmd("OFFSET 0 mm");
      if (density)
        cmd("DENSITY %d", density);
      cmd("SPEED %d", speed);
      cmd("CLS");

      fprintf(stderr,
              "DEBUG: page %d: %ux%u px, mode=%s rotate=%d, bitmap=%zu B, "
              "stream=%zu B in %u blocks (max %zu B)\n",
              page, width, height, coloropt, rotate,
              bitmap_size, stream_len, blocks, max_block);

      emit("BITMAP 0,0,%u,%u,4,", row_bytes, height);

      double t0 = now_seconds();
      if (direct)
      {
        /* Leave packet sizing and backpressure to the CUPS backend. */
        if (failed || job_canceled ||
            fwrite(stream, 1, stream_len, stdout) != stream_len ||
            fflush(stdout) || ferror(stdout))
          failed = 1;
      }
      else
        paced_send(stream, stream_len, drain_stats, fast);
      double elapsed = now_seconds() - t0;

      free(stream);

      cmd(EOL "PRINT 1,%d", copies);
      if (failed || job_canceled)
        goto release;

      fprintf(stderr,
              "DEBUG: page %d sent in %.1f s (%.0f B/s); drain: ok=%u "
              "timeout=%u none=%u ioerr=%u noresp=%u notimpl=%u\n",
              page, elapsed, elapsed > 0 ? stream_len / elapsed : 0,
              drain_stats[CUPS_SC_STATUS_OK],
              drain_stats[CUPS_SC_STATUS_TIMEOUT],
              drain_stats[CUPS_SC_STATUS_NONE],
              drain_stats[CUPS_SC_STATUS_IO_ERROR],
              drain_stats[CUPS_SC_STATUS_NO_RESPONSE],
              drain_stats[7]);
      fprintf(stderr, "INFO: Page %d sent (%ux%u px, %.1fx%.1f mm)\n",
              page, width, height, width_mm, height_mm);

      if (wait_secs && !wait_printer_done(wait_secs, optional, direct))
      {
        fputs("ERROR: Completion unconfirmed. Check printer before retrying.\n", stderr);
        failed = 1;
      }
    }

release:
    free(line);
    free(bitmap);
    free(err_cur);
    free(err_next);
  }

cleanup:
  if (job_file)
    fclose(job_file);
  if (ppd)
    ppdClose(ppd);
  cupsFreeOptions(num_options, options);
  if (status || failed || job_canceled)
  {
    fputs("ERROR: Job failed or canceled\n", stderr);
    return 1;
  }
  return 0;
}
