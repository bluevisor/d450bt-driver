/* Exercise only the input boundary. No device or printer output. */
#include "../src/raster.h"

int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size)
{
  if (!size)
    return 0;
  FILE *input = fmemopen((void *)data, size, "rb");
  if (!input)
    return 0;
  struct raster r;
  cups_page_header2_t h;
  unsigned char line[MAX_WIDTH];
  if (start_raster(&r, input))
    for (unsigned page = 0; page < MAX_PAGES && next_page(&r, &h) == 1; page++)
      for (unsigned y = 0; y < h.cupsHeight; y++)
        if (!read_row(&r, &h, y, line))
          goto done;
done:
  fclose(input);
  return 0;
}

#ifdef SMOKE
#include <stdlib.h>
int main(void)
{
  uint8_t seed[8192], sample[8192];
  size_t size = fread(seed, 1, sizeof(seed), stdin);
  if (!size)
    return 1;
  srand(42);
  for (unsigned i = 0; i < 10000; i++)
  {
    memcpy(sample, seed, size);
    for (unsigned j = 0; j <= i % 8; j++)
      sample[rand() % size] ^= 1u << (rand() % 8);
    LLVMFuzzerTestOneInput(sample, i % 3 ? size : rand() % size);
  }
  return 0;
}
#endif
