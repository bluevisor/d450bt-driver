# D450BT macOS driver

CUPS raster to TSPL for the 203 dpi D450BT. The reference for regression
tests is the D450BT filter at `e1427e61f93ff246b45f6a8ea87b089eb99c93b8`.
D450BT hardware observations below are from the original project.

**WCZ 245BT remains experimental.** A user reported one clear, complete,
correctly sized 4×6 label on macOS 15.8.4 using the original pacing.
The backend advertised `MDL:PM-245-BT` and `CMD:PT-CBP`. The user observed
about a minute before paper moved, then a stopped job because the driver
could not confirm completion. The faster settings below have only been
tested in software. Verify your device, resolution and stock separately.

## Update an existing experimental WCZ Bluetooth queue

If a label printed and its job is stopped, cancel **only that job** in Print
Center with the × button. Retrying could print a duplicate. Wait for an
empty queue and keep other jobs off this filter during the update.
Use the same private Git checkout and developer tools as the prior
installation. Replace the placeholder with the exact URI from `lpstat -v`.

```sh
git pull --ff-only
git diff 50643b1 HEAD
make test
queue=WCZ245BT-experimental
uri='REPLACE_WITH_VERIFIED_URI'
./install.sh --update "$queue" "$uri"
```

This is a filter-only upgrade from 50643b1 or 9a02334. It needs no connected
printer. It builds both versions locally, verifies the installed filter
against known prior builds and checks the queue URI and job list before
replacing the binary. It leaves the PPD, queue and sharing settings intact.
If the byte comparison fails, stop and check the source and toolchain.
To restore the original 50643b1 filter with the queue empty, use
`./install.sh --rollback "$queue" "$uri"`. A source ZIP lacks the prior
Git history needed for these two commands.

Only the exact scheduler queue `WCZ245BT-experimental` selects the new
profile. A known non-Bluetooth URI disables it. The profile applies even
when CUPS omits the device URI. Direct hands the compressed bitmap to
CUPS in one checked write and listens for unsolicited status. It sends
no `SSSGETPRINTING` queries. CUPS and Bluetooth may split the write.

This follows the model 100 transfer behavior observed by static inspection
of the PM-245-BT profile in LabelPrinter 2.19.0.001. It keeps our existing
rendering and page settings. An unpaced transfer could overrun a printer
buffer. For the next needed label, check time to first movement, complete
output and queue exit. If output is incomplete, check the printer and
queue before trying a paced mode. Add `-o WCZMode=Fast` or
`-o WCZMode=Standard` to a future `lp` command for this queue.

| WCZMode | Bytes per drain | Drain timeout | Completion policy |
|---|---:|---:|---|
| Direct (WCZ default) | No drains | — | Passive, allow silence or ACK only |
| Fast | 128 | 20 ms | Allow silence or ACK only |
| Standard | 32 | 50 ms | Allow silence or ACK only |
| Strict | 32 | 50 ms | Require DONE, as on D450BT |

Direct, Fast and Standard wait up to two seconds for initial replies, capped by
`WaitForCompletion`. With silence, EOF or only acknowledgement frames,
CUPS can finish the job **without proof of physical printing**. Missing
back channels behave the same way. Late errors and silent data loss may go
undetected. A reported rejection or I/O failure still fails the job.
Other replies such as `:DOING` or `:PAUSE` require `:DONE` within the
configured deadline. Explicitly setting `WaitForCompletion=0` disables
all back-channel checks, including rejection detection.

On the next real label, check completeness and barcode readability before
trusting the result. If output is incomplete, try Standard on a future
test label. Check for delayed or duplicate output before resubmitting.

## Apple Silicon local checks

Target macOS 11+ on arm64 with Xcode Command Line Tools, Python 3 and
legacy CUPS 2.x PPD/filter support. This is a build target, not a tested
version matrix. Apple deprecated PPD drivers and releases may lack the
Bluetooth backend, CUPS headers/libraries or permission to execute a
third-party filter. Keep SIP and Gatekeeper enabled. Stop on a policy
error or missing prerequisite. Never modify the sealed system volume.

Use a clean private checkout. Review the branch diff, including the PPD,
installer, C sources and headers, and check for untracked files before
building. Run as yourself in Terminal. The following checks need no printer
or administrator access.

```sh
uname -m
sw_vers
/usr/bin/csrutil status
xcode-select -p
git status --short --untracked-files=all
git diff e1427e61f93ff246b45f6a8ea87b089eb99c93b8 HEAD
make test analyze sanitize fuzz
/usr/bin/lipo -archs build/rastertod450bt
/usr/bin/cupstestppd ppd/D450BT.ppd
```

Expect arm64 locally, SIP enabled, both arm64 and x86_64 in the normal
build and passing checks. The tests capture TSPL in memory, simulate
serial I/O and exercise installer functions without running installation.
Linux needs CUPS 2 development headers (Debian `libcups2-dev` and
`libcupsimage2-dev`), GCC with `-fanalyzer` or Clang and sanitizer
runtimes. Sanitizers build for the host and disable miniLZO's unaligned
access optimizations. `make fuzz` mutates two input seeds 10,000 times each.
For longer runs use `clang -fsanitize=fuzzer,address,undefined tests/fuzz.c
-o build/fuzzer` with a local libFuzzer runtime and a raster corpus.

## Optional local installation

Pair only the intended unit. Close other printer apps. Check that `lpstat -H` reports the local CUPS socket. The examples below
assume `/private/var/run/cupsd`. Record the current
queues, confirm no job or other administrator is changing the configuration,
and identify one exact direct URI by comparing discovery with the verified
device connected and disconnected. Never guess from list order or name.

```sh
/usr/bin/lpstat -h /private/var/run/cupsd -v
/usr/sbin/lpinfo --include-schemes bluetooth --timeout 30 -v
```

For USB, replace `bluetooth` with `usb`. Set `uri` to the exact second field, including any query, in single quotes.
Choose **one** queue. For a verified D450BT use

```sh
queue=D450BT
uri='REPLACE_WITH_VERIFIED_URI'
./install.sh --check "$queue" "$uri"
```

The check only verifies local discovery and queue name availability.
It does not build, request sudo, install or send a job. Once you have
confirmed protocol compatibility and reviewed the source, install with

```sh
./install.sh "$queue" "$uri"
```

For a separately verified experimental trial only, set
`queue=WCZ245BT-experimental` instead before both commands.
The script checks for a unique direct USB or Bluetooth match, asks you
to retype the queue name, and uses interactive sudo. It builds afresh in
private temporary storage and creates a dedicated directory under an
existing root-owned, non-group/world-writable `/Library/Printers`.
It gives CUPS a temporary PPD with the absolute filter path. No global
PPD is installed. An existing destination or driver directory stops setup.
The final name check and CUPS queue creation are separate operations.
Keep the checkout private and avoid concurrent administration.

Verify the device URI, driver, disabled sharing and unchanged other queues
before printing. Check that the installed PPD references the new filter.

```sh
/usr/bin/lpstat -h /private/var/run/cupsd -v
/usr/bin/lpoptions -h /private/var/run/cupsd -p "$queue"
/usr/bin/sudo /usr/bin/grep '^\*cupsFilter:' "/etc/cups/ppd/$queue.ppd"
```

Look for `printer-is-shared=false` or verify sharing is off in System
Settings. With matching 4×6 stock and a trusted one-page PDF, start with
one non-sensitive test label. Watch for incorrect feed, orientation and
darkness. Check physical output before retrying any failed job.

```sh
/usr/bin/lp -h /private/var/run/cupsd -d "$queue" -n 1 -o media=w288h432 ./one-page.pdf
/usr/bin/lpstat -h /private/var/run/cupsd -o "$queue"
```

Queue administration uses the local Unix socket reported by `lpstat -H`.
A TCP connection to localhost can prompt separately for a CUPS root
password after sudo succeeds. Cancel that prompt with Ctrl+C. Keep the
root account and CUPS authentication policy unchanged. The legacy driver
deprecation warning alone does not indicate failure.

## Interrupted installation

If your own install copied the filter but no queue appears in `lpstat -v`,
keep the same checkout, SDK and compiler. With the original queue and URI
variables set, run `./install.sh --resume "$queue" "$uri"` as yourself.
This repeats device and destination checks and compares a fresh build
byte for byte with the root-owned filter before requesting sudo. It only
creates the unshared queue. It never replaces the filter. If the files
differ (even due to build variation), stop and investigate. If CUPS stalls,
record the last progress line and check `lpstat -v` again before retrying.

## Removal and partial installations

Set `queue` to the exact name created above. Verify its URI, installed
PPD filter path and empty job list first. If a queue predates this
installation, leave it alone. Skip queue removal if creation failed.
Remove the filter only after confirming it belongs to this installation
and no remaining queue uses it. If unsure, leave the files in place.

```sh
/usr/bin/lpstat -h /private/var/run/cupsd -v "$queue"
/usr/bin/lpstat -h /private/var/run/cupsd -o "$queue"
/usr/bin/sudo /usr/bin/grep -F /Library/Printers/D450BT/rastertod450bt /etc/cups/ppd/*.ppd
```

Run the following individually after the checks. Stop on any unexpected
result. The last command only removes an empty directory.

```sh
/usr/bin/sudo /usr/sbin/lpadmin -h /private/var/run/cupsd -x "$queue"
/usr/bin/sudo /bin/rm /Library/Printers/D450BT/rastertod450bt
/usr/bin/sudo /bin/rmdir /Library/Printers/D450BT
```

## Input and failure handling

The filter accepts native and swapped CUPS raster v1/v3 and compressed
v2 with packed, single-channel W (white high) or K (black high) at 1 or
8 bits, 203 dpi, exact row lengths and PPD dimensions within three pixels
of point conversion. Limits are 868 × 3047 pixels, 100 pages, 64 MiB of
decoded rows, 99 copies per page and 16 KiB of option text. The narrow
reader checks header fields before allocation and rejects incomplete
PackBits runs. Other raster formats require conversion first.

Pages are validated and compressed individually. Already transmitted bytes
or earlier pages cannot be recalled. A drain timeout supplies pacing only.
The D450BT completion check requires a back channel and a `:DONE` reply.
Rejection, EOF or a deadline without completion fails the job. ACK alone
means acceptance. Use `WaitForCompletion=0` only if you explicitly accept
unconfirmed delivery, including for offline capture. A blocked OS write
or an interrupted Bluetooth link can still leave partial or lost output.

## Print

```sh
lp -d D450BT -o media=w288h432 file.pdf        # 4x6"
lp -d D450BT -o media=w144h90 file.pdf         # 2x1.25"
lp -d D450BT -o media=Custom.283x430 file.pdf  # custom, points
```

Options:
- `-o ColorOption=GrayScale|None|FloydSteinberg` — rendering (see below);
  default GrayScale
- `-o DegreeOfGrayRecognition=1..7` — GrayScale black floor (default 4 = 128)
- `-o BlackLevel=1..8` — B&W threshold (default 2 = 160)
- `-o Darkness=1..15|PrinterDefault` (default 8), `-o zePrintRate=2..6`
- `-o zeMediaTracking=Web|Mark|Continuous` (vendor spellings Gap/BLine ok),
  `-o GapHeight=2..6`, `-o GapOffset=0..3`
- `-o Rotate=180` — rotate output 180°
- `-o WaitForCompletion=0|15|60|180` — poll printer until :DONE after PRINT
  (default 60 s, 0 disables, WCZ exceptions above)

### Rendering modes

| Mode | Algorithm | 4x6 photo stream | Use for |
|---|---|---|---|
| `GrayScale` (default) | Bayer 8×8 ordered dither (vendor-exact) | ~25 KB | everything; fast transfers |
| `None` | global threshold at 160 (vendor-exact) | ~2 KB | pure text/barcodes |
| `FloydSteinberg` | error diffusion | ~120 KB | best photo quality |

The original project reported all three printing 4×6 over Bluetooth, including a 121 KB FS
stream containing an LZO block expanded past the 4096-byte chunk size
(4116 B).
GrayScale is default because its streams are ~5× smaller (faster
transfers) and it matches the vendor byte-for-byte.

## Direct protocol testing (optional)

Prefer CUPS. Serial access can hang in the kernel even with nonblocking
flags. Confirm the exact paired macOS callout path and model independently.
Use only a dedicated printer port. The tools cannot authenticate the device.
Use a small test pattern as large uncompressed bitmaps can be lost.

```sh
python3 tools/d450_print.py --model D450BT --port '/dev/cu.REPLACE_ME' --test
```

Choose exactly one of `--test`, `--text 'HELLO'` or a trusted PNG/JPEG
(Pillow required). Text accepts 1–128 printable ASCII characters excluding
double quotes and backslashes. Images are limited to 8 MB and 16 MP and
must fit the specified label. `tools/bt_send.py` requires the same model
and port arguments and accepts **arbitrary raw commands** from a file or
stdin up to 1 MiB. Only use independently reviewed payloads. Both tools
support the explicit model `WCZ245BT-experimental`. Writes have a 25 s
idle limit and a 180 s overall budget. Neither tool verifies delivery.

## Protocol notes

Reverse-engineered from the vendor filter
(`/usr/libexec/cups/filter/rastertolabeltspl`, x86_64, unstripped; macOS
build v?, Linux build v2.10 has DWARF symbols) plus the community spec at
<https://github.com/thermal-label/labelife> (`docs/protocol/tspl.md`).

Per page (vendor command order, byte-exact):

```
SIZE <w> mm,<h> mm          # integer mm, rounded
REFERENCE 0,0
DIRECTION 0,0
GAP <g>.0 mm,<o> mm         # or BLINE <g> mm,<o> mm | GAP 0 mm,0 mm
SET TEAR ON
OFFSET 0 mm
DENSITY <1-15>              # only when Darkness is set
SPEED <ips>
CLS
BITMAP 0,0,<rowBytes>,<rows>,4,<stream>
PRINT 1,<copies>
```

Line terminator `\r\n`. Raster input is 8-bit gray (`cupsColorSpace 0`,
255 = white) at 203 dpi.

### Rendering (vendor-exact, from disassembly)

- **GrayScale** (`gray==1` in vendor): pixel ≥ 246 → white; pixel <
  `graylevellist[DegreeOfGrayRecognition-1]` (192,160,144,**128**,96,64,16)
  → black; otherwise black iff pixel ≤ 4×Bayer8[y%8][x%8] (standard Bayer
  8×8 index matrix).
- **B&W**: black iff pixel ≤ `blacklevellist[BlackLevel-1]`
  (192,**160**,144,128,112,96,64,0).
- Vendor PPD claims `DefaultRotate: 1` (180°) but with no explicit option
  the filter's global stays 0 — effective default is unrotated.

### BITMAP mode 4 (required over Bluetooth)

The printer's Bluetooth link **silently discards large uncompressed
BITMAPs**. The vendor's Bluetooth PPDs (`cupsModelNumber` = model + 100,
e.g. 21 → 121) switch the filter to BITMAP mode 4:

- 1bpp bitmap (bit 0 = black), split into 4096-byte chunks
- each chunk compressed with **LZO1X-1** (the filter vendors minilzo;
  so do we, in `src/minilzo/`)
- each block framed as `<u32le compressed-length><compressed bytes>`
- stream terminated by a u32le `0`

Other modes (per labelife spec): 0/1/2 = stock TSPL II uncompressed
(vendor uses mode 1 for D450 over USB, 128-byte pacing); mode 3 =
whole-frame LZO with decimal-ASCII length.

### Pacing / flow control (vendor "SendNowAndRead")

The D450BT profile writes the framed stream in **32-byte slices**; after
each slice it flushes stdout and issues
`cupsSideChannelDoRequest(CUPS_SC_CMD_DRAIN_OUTPUT, timeout=0.05)` (0.01
in the Linux build) — i.e. it asks the *backend* to confirm delivery to
the device before sending more. It is **not** a back-channel read (an
earlier version of this driver replicated the wrong call). macOS's
bluetooth backend responds to side-channel commands, so this is real
flow control when supported and degrades to 50 ms/slice pacing when not.

### Status channel (SPP)

- Per-job ACK: printer sends `7E 01 7E` (accepted) / `7E 00 7E`
  (rejected → vendor apps resend up to 3×).
- Text queries (`\r\n`-terminated): `SSSGETPRINTING` → `:DOING/:DONE/
  :PAUSE`, `SSSGETPAPER` → `:YES/:JAM/:EMPTY`, `SSSGETSN`,
  `SSSGETVERSION`, `SSSGETBMAPMODE`, `SSSCANCELPRINT`; `INITIALPRINTER`
  = soft reset. Binary query `1F 11 2F` → records `1A 1D 00` (free) /
  `1A 1D 01` (busy) (used by the vendor filter's `waitPrinter()` — dead
  code in the macOS build).
- Except in WCZ Direct mode, our filter polls `SSSGETPRINTING` after `PRINT` (option
  `WaitForCompletion`) and logs ACK/NACK frames to the job log.

### Large-job failure over Bluetooth (history — resolved)

Symptom: jobs transmitted fully but never printed (33 KB FS 4×6 streams;
small FS labels fine; vendor 17.5 KB jobs fine). Suspected firmware
input-buffer ceilings and LZO chunk limits were both eventually
**refuted**: a 121 KB FS stream containing a 4116 B expanded block
prints fine. The real culprits were transport-level: the Labelife app's
BLE session suppresses SPP printing while it is open, and a Bluetooth
link flap during transfer silently discards buffered job data (the CUPS
backend does not retransmit — the job still reports "completed"). Keep
Labelife closed and don't touch the radio (e.g. blueutil) mid-transfer.
The instrumentation (drain stats + ACK/NACK + SSSGETPRINTING) will
pinpoint any recurrence.

## License

GPL-2.0 (see `LICENSE`) — required by the vendored
[miniLZO](https://www.oberhumer.com/opensource/lzo/) in `src/minilzo/`.

The four miniLZO 2.10 source files are unchanged from the audited commit
(previously compared with the nemequ/lzo mirror). The filter uses only
compression. No runtime dependency downloads or telemetry are needed.
