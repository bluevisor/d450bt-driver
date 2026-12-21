import hashlib
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path("tools").resolve()))
import bt_send
import d450_print


def raster(fields=None, pixels=None, sync=b"3SaR"):
    header = bytearray(1796)
    values = {5: 203, 6: 203, 24: 10, 25: 10, 29: 28, 30: 28,
              32: 8, 33: 8, 34: 28, 41: 1}
    values.update(fields or {})
    for index, value in values.items():
        struct.pack_into("<I" if sync.endswith(b"R") else ">I", header,
                         256 + 4 * index, value)
    return sync + header + (pixels if pixels is not None else bytes(range(28)) * 28)


def label_raster():
    # Synthetic 4 x 6 inch label at 203 dpi.
    pixels = 812 * 1218
    return raster({24: 288, 25: 432, 29: 812, 30: 1218, 34: 812},
                  (bytes(range(256)) * ((pixels + 255) // 256))[:pixels])


def run(data, options="", copies="1", reply=None, stdout=subprocess.PIPE):
    wait = "0" if reply is None else "2"
    args = [os.getenv("FILTER", "build/rastertod450bt"), "1", "tester", "label",
            copies, "WaitForCompletion=" + wait + " " + options]
    if reply is not None:
        args = ["bash", "-c", 'exec 3< <(printf "%b" "$1"); shift; exec "$@"',
                "_", reply] + args
    return subprocess.run(args, input=data, stdout=stdout, stderr=subprocess.PIPE,
                          env=dict(os.environ, PPD="ppd/D450BT.ppd"), timeout=8)


class Filter(unittest.TestCase):
    def rejected(self, *args):
        result = run(*args)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, b"")
        self.assertNotIn(b"Sanitizer", result.stderr)

    def test_header(self):
        for key, value in [(5, 300), (24, 0), (25, 1081), (29, 0), (30, 0),
                           (32, 1), (33, 24), (34, 27), (34, 29), (35, 1),
                           (36, 1), (41, 3)] + [(k, 0xffffffff) for k in range(29, 37) if k != 31]:
            self.rejected(raster({key: value}))
        self.rejected(raster({32: 1, 33: 1, 34: 3}))
        for data in [b"", b"junk", raster()[:100], raster()[:-1],
                     raster(pixels=b"\x1b\xe5short", sync=b"2SaR"),
                     raster(pixels=b"\x1c\x80", sync=b"2SaR"),
                     raster(pixels=b"\x1b\x1c\xff", sync=b"2SaR")]:
            self.rejected(data)
        self.assertEqual(run(raster() + b"x").returncode, 1)

    def test_limits(self):
        page = raster()[4:]
        result = run(b"3SaR" + page * 101)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.count(b"PRINT 1,1"), 100)

    def test_options(self):
        for option in ["copies=-1", "Darkness=8x", "Darkness=16", "GapOffset=-1", "GapHeight=7",
                       "zePrintRate=0", "Rotate=1", "BlackLevel=9", "ColorOption=other",
                       "WaitForCompletion=181", "DegreeOfGrayRecognition=0", "Darkness="]:
            self.rejected(raster(), option)
        for copies in ["0", "-1", "100", "1e3", "9" * 128]:
            self.rejected(raster(), "", copies)

    def test_output(self):
        result = run(raster())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.endswith(b"\r\nPRINT 1,1\r\n"))
        self.assertEqual(hashlib.sha256(result.stdout).hexdigest(), "7c192ee203cdb87e3aacbc2576b244e09aa7ae4716b15991ada66459f0628cc9")
        self.assertEqual(run(raster(sync=b"RaS3")).stdout, result.stdout)
        self.assertEqual(run(raster(pixels=b"\x1b\x1b\0", sync=b"RaS2")).stdout,
                         result.stdout)
        for space, fill in [(0, 0), (3, 255)]:
            self.assertEqual(run(raster({32: 1, 33: 1, 34: 4, 36: space},
                                        bytes([fill]) * 112)).stdout, result.stdout)

    def test_status(self):
        self.assertEqual(run(raster(), reply=r"\x7e\x01\x7e:DONE").returncode, 0)
        self.assertEqual(run(raster(), reply="a" * 62 + ":DONE").returncode, 0)
        self.assertEqual(run(raster(), reply="a" * 63 + r"\x7e\x00\x7e:DONE").returncode, 1)
        for reply in [r"\x7e\x00\x7e:DONE", ":DOING", ""]:
            self.assertEqual(run(raster(), reply=reply).returncode, 1)

    @patch.dict(os.environ, PRINTER="WCZ245BT-experimental", DEVICE_URI="bluetooth://test")
    def test_wcz_status(self):
        for reply in ["", r"\x7e\x01\x7e", r"\x7e\x01\x7e" * 2, ":DONE"]:
            result = run(raster(), reply=reply)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(b"Physical completion unknown" in result.stderr, reply != ":DONE")
        for reply in [":PAUSE", ":DOING", "garbage", r"\x7e\x00\x7e:DONE",
                      " " * 63 + r"\x7e\x00\x7e", r"\x7e\x01\x7e:PAUSE"]:
            self.assertEqual(run(raster(), reply=reply).returncode, 1)
        self.assertEqual(run(raster(), "WCZMode=Strict", reply="").returncode, 1)
        self.rejected(raster(), "WCZMode=invalid")

    def test_wcz_drain(self):
        # A 46-byte framed stream fits one WCZ slice. Preload a CUPS
        # side-channel response, so no timing or printer is involved.
        for status in [None, 1, 2]:  # Direct, Fast OK, Fast IO_ERROR
            backend, channel = socket.socketpair()
            with backend, channel, tempfile.NamedTemporaryFile() as job:
                job.write(raster())
                job.flush()
                options = "WaitForCompletion=0"
                if status:
                    options += " WCZMode=Fast"
                    backend.sendall(bytes([2, status, 0, 0]))
                args = ["bash", "-c", 'exec 4<&0; exec "$@"', "_",
                        os.getenv("FILTER", "build/rastertod450bt"), "1", "tester",
                        "label", "1", options, job.name]
                result = subprocess.run(args, stdin=channel, capture_output=True, timeout=3,
                                        env=dict(os.environ, PRINTER="WCZ245BT-experimental",
                                                 DEVICE_URI="bluetooth://test", PPD="ppd/D450BT.ppd"))
                channel.close()
                backend.settimeout(1)
                if status is None:
                    self.assertEqual(backend.recv(1), b"")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, run(raster()).stdout)
                    continue
                self.assertEqual(backend.recv(128), bytes([2, 0, 0, 0]))
                self.assertEqual(backend.recv(1), b"")
                self.assertEqual(result.returncode, status - 1, result.stderr)
                self.assertEqual(b"PRINT 1,1" in result.stdout, status == 1)

    def test_wcz_pacing(self):
        data = raster()
        baseline = run(data)
        for printer, uri, mode, size in [
            ("WCZ245BT-experimental", "bluetooth://test", "WCZMode=Fast", 128),
            ("WCZ245BT-experimental", "bluetooth://test", "WCZMode=Standard", 32),
            ("WCZ245BT-experimental", "usb://test", "WCZMode=Direct", 32),
            ("D450BT", "bluetooth://test", "WCZMode=Direct", 32),
        ]:
            with patch.dict(os.environ, PRINTER=printer, DEVICE_URI=uri):
                result = run(data, mode)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, baseline.stdout)
            self.assertIn(f"pacing {size} bytes".encode(), result.stderr)

    @patch.dict(os.environ, PRINTER="WCZ245BT-experimental", DEVICE_URI="bluetooth://test")
    def test_wcz_silent_pipe(self):
        reader, writer = os.pipe()
        with os.fdopen(reader, "rb") as channel, os.fdopen(writer, "wb"), tempfile.NamedTemporaryFile() as job:
            job.write(raster())
            job.flush()
            args = ["bash", "-c", 'exec 3<&0; exec "$@"', "_",
                    os.getenv("FILTER", "build/rastertod450bt"), "1", "tester",
                    "label", "1", "WaitForCompletion=60", job.name]
            start = time.monotonic()
            result = subprocess.run(args, stdin=channel, capture_output=True, timeout=5)
            self.assertGreaterEqual(time.monotonic() - start, 1.9)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"Physical completion unknown", result.stderr)
        self.assertEqual(result.stdout.count(b"PRINT 1,1"), 1)
        self.assertNotIn(b"SSSGETPRINTING", result.stdout)

    def test_wcz_label(self):
        data = label_raster()
        with patch.dict(os.environ, PRINTER="D450BT"):
            os.environ.pop("DEVICE_URI", None)
            baseline = run(data, reply=":DONE")
        self.assertEqual(baseline.returncode, 0, baseline.stderr)
        self.assertTrue(baseline.stdout.endswith(b"SSSGETPRINTING\r\n"))
        with patch.dict(os.environ, PRINTER="WCZ245BT-experimental", DEVICE_URI="bluetooth://test"):
            result = run(data, reply=":DONE")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, baseline.stdout[:-len(b"SSSGETPRINTING\r\n")])
        self.assertNotIn(b"pacing ", result.stderr)

    @patch.dict(os.environ, PRINTER="WCZ245BT-experimental", DEVICE_URI="bluetooth://test")
    def test_wcz_short_write(self):
        # Limit only the child output file, allowing the header and part
        # of the compressed image. Ignore SIGXFSZ so fwrite reports failure.
        args = ["bash", "-c", """trap '' XFSZ && ulimit -f 1 && exec "$@" """, "_",
                os.getenv("FILTER", "build/rastertod450bt"), "1", "tester",
                "label", "1", "WaitForCompletion=0"]
        with tempfile.TemporaryFile() as out:
            result = subprocess.run(args, input=label_raster(), stdout=out,
                                    stderr=subprocess.PIPE, timeout=5)
            out.seek(0)
            self.assertIn(b"BITMAP ", out.read())
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn(b"Page 1 sent", result.stderr)

    def test_timeout(self):
        # Keep a silent writer in the parent. A shell helper sleeping in
        # the background can retain capture descriptors after filter exit.
        reader, writer = os.pipe()
        with os.fdopen(reader, "rb") as channel, os.fdopen(writer, "wb"), tempfile.NamedTemporaryFile() as job:
            job.write(raster())
            job.flush()
            args = ["bash", "-c", 'exec 3<&0; exec "$@"', "_",
                    os.getenv("FILTER", "build/rastertod450bt"), "1", "tester",
                    "label", "1", "WaitForCompletion=1", job.name]
            start = time.monotonic()
            result = subprocess.run(args, stdin=channel, capture_output=True, timeout=3)
            self.assertGreaterEqual(time.monotonic() - start, 0.95)
        self.assertIn(b"SSSGETPRINTING", result.stdout)
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"Completion unconfirmed", result.stderr)

    @unittest.skipUnless(Path("/dev/full").exists(), "Linux write failure")
    def test_write_error(self):
        with open("/dev/full", "wb") as out:
            self.assertEqual(run(raster(), stdout=out).returncode, 1)

    def test_multiple_blocks(self):
        # Complete TSPL hashes from audited e1427e6, including framing.
        data = raster({24: 108, 25: 144, 29: 305, 30: 406, 34: 305},
                      bytes((i * 17 + i // 97) % 256 for i in range(305 * 406)))
        cases = {
            "": "e496c36d6aa62e64f42c18dfbd6ae9ba01e7cf979ceed1f4efb9d3a8fdf1775d",
            "ColorOption=None Rotate=180":
                "b326b908182644bb8458c3036cc64aa09ceed33e58aa84b145f8a5525cbc992c",
            "ColorOption=FloydSteinberg zeMediaTracking=Mark Darkness=PrinterDefault":
                "7dfe5266757f4ccd8d29b040194474820836d84563edbd68d5986e236cd55992",
        }
        for options, digest in cases.items():
            result = run(data, options)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(hashlib.sha256(result.stdout).hexdigest(), digest)

    def test_cancel(self):
        args = [os.getenv("FILTER", "build/rastertod450bt"), "1", "tester", "label",
                "1", "WaitForCompletion=0"]
        with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=dict(os.environ, DEVICE_URI="test")) as proc:
            proc.stdin.write(raster())
            proc.stdin.flush()
            self.assertTrue(proc.stdout.readline().startswith(b"SIZE "))
            proc.terminate()
            out, _ = proc.communicate(timeout=3)
            self.assertNotEqual(proc.returncode, 0)
            self.assertNotIn(b"PRINT ", out)


class Installer(unittest.TestCase):
    def test_discovery_check(self):
        # Substitute commands in a private copy, never the installed script.
        script = Path("install.sh").read_text().replace("/usr/bin/lpstat", "mock_stat")
        script = script.replace("/usr/sbin/lpinfo", "mock_info")
        mocks = """
mock_stat() {
    case "$*" in
        -H) echo "$SERVER" ;;
        "-h $SERVER -v") echo "$DIAGNOSTIC" >&2; return 1 ;;
        "-h $SERVER -e") echo "$DESTINATIONS"; return "$LIST_STATUS" ;;
        *) return 2 ;;
    esac
}
mock_info() {
    [[ "$*" == "--include-schemes $SCHEME --timeout 30 -v" ]] || return 2
    echo "direct $SCHEME://test"
}
"""
        empty = "lpstat: No destinations added."
        localized = "lpstat: 沒有加入目標。"
        mac = "/private/var/run/cupsd"
        for server, scheme, message, names, status, success in [
            ("localhost:631", "bluetooth", empty, "", 0, True),
            ("/private/var/run/cups/cups.sock", "usb", empty, "", 0, True),
            (mac, "bluetooth", localized, "Lexmark_MC3224dwe", 0, True),
            (mac, "bluetooth", localized, "wcz245bt-experimental", 0, False),
            (mac, "bluetooth", localized, "", 1, False),
            (mac, "bluetooth", "lpstat: Bad file descriptor", "", 0, False),
            (mac + ".other", "bluetooth", localized, "", 0, False),
            ("remote:631", "bluetooth", empty, "", 0, False),
        ]:
            with tempfile.NamedTemporaryFile(mode="w") as copy:
                copy.write(mocks + script)
                copy.flush()
                result = subprocess.run(
                    ["bash", copy.name, "--check", "WCZ245BT-experimental", scheme + "://test"],
                    env=dict(os.environ, SERVER=server, SCHEME=scheme, DIAGNOSTIC=message,
                             DESTINATIONS=names, LIST_STATUS=str(status)),
                    capture_output=True, text=True)
            self.assertEqual(result.returncode == 0, success, result.stderr)
            self.assertEqual("No changes made" in result.stdout, success)

    def test_resume(self):
        # Exercise a private copy with no real admin, printer or compiler calls.
        script = Path("install.sh").read_text()
        script = script.replace("/Library/Printers", "$ROOT/printers")
        script = script.replace("/private/tmp", "$ROOT")
        script = script.replace("/usr/bin/git", "mock_git")
        script = script.replace("/usr/bin/stat", "mock_stat")
        script = script.replace("/usr/bin/sudo", "mock_sudo")
        script = script.replace("/usr/bin/lpstat", "mock_lpstat")
        script = script.replace("/usr/sbin/lpinfo", "mock_info")
        script = script.replace("/usr/bin/env -i", "mock_build")
        script = script.replace("[[ $EUID != 0 && -t 0 && -t 1 ]]", "true")
        mocks = """
mock_stat() {
    case "$2" in
        %u) echo 0 ;;
        %Lp) echo 755 ;;
        %u:%g:%Lp) echo "$META" ;;
        *) return 1 ;;
    esac
}
mock_lpstat() {
    if [[ $1 == -H ]]; then echo /private/var/run/cupsd; return; fi
    [[ $1 == -h && $2 == /private/var/run/cupsd ]] || return 2
    case "$3" in
        -e) echo "$EXISTING" ;;
        -v) if [[ $# == 4 ]]; then echo "${4}的裝置： bluetooth://${FOUND:-test}"; fi ;;
        -o) echo "$EXISTING" ;;
    esac
}
mock_info() { echo "direct bluetooth://test"; }
mock_git() {
    if [[ $1 == hash-object ]]; then cat "$3"; else echo "$4"; fi
}
mock_build() {
    if [[ -d $stage/old ]]; then
        case $(cat "$stage/old/rastertod450bt.c") in
            e30d2ce010c163bd8416273064f5bad76629f09d) printf original > "$stage/old/filter" ;;
            38af9080dfac882446943f1a6047138c113e62fb) printf fast > "$stage/old/filter" ;;
            *) return 1 ;;
        esac
        return
    fi
    printf reviewed > "$stage/filter"
    mkdir "$stage/compiler-cache"
    ln -s "$ROOT/ppd" "$stage/link"
}
mock_sudo() {
    echo "$*" >> "$ROOT/log"
    if [[ $1 == /usr/bin/install ]]; then cp "$9" "${10}"; return; fi
    if [[ $1 == /usr/sbin/lpadmin && $DENY == yes ]]; then
        echo "lpadmin: Unauthorized" >&2
        return 1
    fi
}
"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            driver = root / "printers" / "D450BT"
            driver.mkdir(parents=True)
            (root / "ppd").mkdir()
            (root / "ppd/D450BT.ppd").write_bytes(Path("ppd/D450BT.ppd").read_bytes())
            copy = root / "install.sh"
            copy.write_text(mocks + script)
            target = driver / "rastertod450bt"
            log = root / "log"
            queue = "WCZ245BT-experimental"
            for mode, before, after, uri, jobs in [
                ("--update", b"original", b"reviewed", "test", ""),
                ("--update", b"fast", b"reviewed", "test", ""),
                ("--rollback", b"reviewed", b"original", "test", ""),
                ("--update", b"original", None, "other", ""),
                ("--update", b"original", None, "test", "stopped job"),
                ("--update", b"unknown", None, "test", ""),
            ]:
                log.write_text("")
                target.write_bytes(before)
                result = subprocess.run(
                    ["bash", copy, mode, queue, "bluetooth://test"],
                    input=queue + "\n", text=True, capture_output=True,
                    env=dict(os.environ, ROOT=folder, META="0:0:755", EXISTING=jobs,
                             FOUND=uri, DENY="no"))
                self.assertEqual(result.returncode == 0, after is not None, result.stderr)
                self.assertEqual(target.read_bytes(), after or before)
                calls = log.read_text().splitlines()
                if after:
                    self.assertEqual(len(calls), 2)
                    self.assertTrue(calls[1].startswith("/usr/bin/install -S "))
                else:
                    self.assertEqual(calls, [])
            for mode, data, meta, existing, success in [
                ("--resume", b"reviewed", "0:0:755", "", True),
                ("--resume", b"changed", "0:0:755", "", False),
                ("--resume", b"reviewed", "501:0:755", "", False),
                ("--resume", b"reviewed", "0:0:777", "", False),
                ("--resume", b"reviewed", "0:0:755", "D450BT", False),
                ("", b"reviewed", "0:0:755", "", False),
                ("--resume", None, "0:0:755", "", False),
            ]:
                log.write_text("")
                if data is None:
                    target.unlink()
                    target.symlink_to(root / "ppd/D450BT.ppd")
                else:
                    target.write_bytes(data)
                result = subprocess.run(
                    ["bash", copy, *mode.split(), "D450BT", "bluetooth://test"],
                    input="D450BT\n", text=True, capture_output=True,
                    env=dict(os.environ, ROOT=folder, META=meta, EXISTING=existing, DENY="no"))
                self.assertEqual(result.returncode == 0, success, result.stderr)
                self.assertEqual(list(root.glob("d450bt.*")), [])
                self.assertTrue((root / "ppd/D450BT.ppd").is_file())
                calls = log.read_text().splitlines()
                if success:
                    self.assertEqual(len(calls), 2)
                    self.assertEqual(calls[0], "-v")
                    self.assertTrue(calls[1].startswith("/usr/sbin/lpadmin -h /private/var/run/cupsd -p D450BT "))
                    self.assertIn("printer-is-shared=false", calls[1])
                    denied = subprocess.run(
                        result.args, input="D450BT\n", text=True, capture_output=True,
                        env=dict(os.environ, ROOT=folder, META=meta, EXISTING=existing, DENY="yes"))
                    self.assertEqual(denied.returncode, 1)
                    self.assertIn("Unauthorized", denied.stderr)
                    self.assertEqual(list(root.glob("d450bt.*")), [])
                    self.assertEqual(target.read_bytes(), data)
                    self.assertEqual(len(log.read_text().splitlines()), 4)
                else:
                    self.assertEqual(calls, [])

    def test_selection(self):
        for listing, success in [("direct bluetooth://other", False),
                                 ("direct bluetooth://ab\ndirect bluetooth://ab", False),
                                 ("direct bluetooth://aB", False),
                                 ("direct bluetooth://other\ndirect bluetooth://ab", True)]:
            result = subprocess.run(["bash", "-c", "source ./install.sh; unique_device bluetooth://ab"],
                                    text=True, input=listing + "\n")
            self.assertEqual(result.returncode == 0, success)

    def test_queue(self):
        for configured, names, success in [("device for d450bt: usb://other", "", False),
                                           ("", "D450BT/default", False),
                                           ("device for D450BT2: usb://other", "D450BT2", True)]:
            result = subprocess.run(["bash", "-c",
                                     'source ./install.sh; queue=D450BT; reject_existing "$1" "$2"',
                                     "_", configured, names], stderr=subprocess.PIPE)
            self.assertEqual(result.returncode == 0, success)

    def test_path(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "bad ' $(touch PWNED) ; &\n"
            folder.mkdir()
            script = folder / "install.sh"
            script.write_bytes(Path("install.sh").read_bytes())
            subprocess.run(["bash", "-c", 'source "$1"; enter_source "$1"; [[ . -ef "$2" ]]',
                            "_", script, folder], cwd=root, check=True)
            self.assertFalse((Path(root) / "PWNED").exists())


class Direct(unittest.TestCase):
    def test_commands(self):
        for text in ['"', "x\rPRINT 1,2", "\n", "\x00", "á", "a" * 129, "\\"]:
            with self.assertRaises(ValueError):
                d450_print.text_cmd(text)
        self.assertTrue(d450_print.text_cmd("Hello").endswith(b'"Hello"\r\n'))
        for width in [0, 109, float("inf"), float("nan")]:
            with self.assertRaises(ValueError):
                d450_print.build_header(width, 10)

    def test_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "data"
            path.write_bytes(b"123")
            self.assertEqual(bt_send.read_file(path, 3), b"123")
            with self.assertRaises(ValueError):
                bt_send.read_file(path, 2)
            link = Path(folder) / "link"
            link.symlink_to(path)
            with self.assertRaises(OSError):
                bt_send.read_file(link, 3)

    def test_device(self):
        for port in ["/tmp/a", "/dev/cu../a", "/dev/tty", "/dev/cu.a\n"]:
            with self.assertRaises(ValueError):
                bt_send.send(b"x", port, "D450BT")
        with self.assertRaises(ValueError):
            bt_send.send(bytes(bt_send.MAX_BYTES + 1), "/dev/cu.test", "D450BT")

    @patch("bt_send.time.sleep")
    @patch("bt_send.select.select", return_value=([], [9], []))
    @patch("bt_send.os")
    def test_serial(self, system, select, sleep):
        system.open.return_value = 9
        system.fstat.return_value.st_mode = 0o020000
        system.write.side_effect = [BlockingIOError(), 1, 2]
        args = (b"abc", "/dev/cu.test", "D450BT")
        bt_send.send(*args)
        system.write.assert_called_with(9, b"bc")
        system.close.assert_called_with(9)
        system.write.side_effect = [0]
        with self.assertRaises(OSError):
            bt_send.send(*args)
        with patch("bt_send.time.monotonic", side_effect=[0, 0, 181]):
            with self.assertRaises(TimeoutError):
                bt_send.send(*args)
