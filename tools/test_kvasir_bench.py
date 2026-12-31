#!/usr/bin/env python3
"""kvasir_bench's parts that need no board (tools/kvasir_bench.py and its package kvasir_bench_lib): the command
line's shape, the image and session seams, profile ranking, the record decoders, the printer guards, chip commands."""
import argparse
import atexit
import collections
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import unittest.mock
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ next to the imported tools

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tests" / "tooling"))
import armtc  # noqa: E402  when a missing tool is a skip or a failure

spec = importlib.util.spec_from_file_location(
    "kvasir_bench", HERE / "kvasir_bench.py")
assert spec is not None and spec.loader is not None
kb = importlib.util.module_from_spec(spec)
# puts tools/ and the package's tool directories on sys.path
spec.loader.exec_module(kb)
import uc_log_client  # noqa: E402
import kvasir_elf  # noqa: E402
from kvasir_bench_lib import (commands, coverage_data, gdb_stub, image, owners, printer, profiling, records,  # noqa: E402
                              session, trees)


STT_OBJECT, STT_FUNC = 1, 2     # ELF32_ST_TYPE


printer_owner = owners.printer_owner

# this file's own options (at its end), as `python3 test_kvasir_bench.py CliShape --write-golden` gives them
OPTIONS = types.SimpleNamespace(write_golden=False, gdb_elf=None)


def setUpModule():
    """The printers of these tests are rows with a made-up pid: whose a real process of that number is must not count
    (FakeBoard looks at its own processes), and neither must the claims there are on this PC."""
    for patch in (unittest.mock.patch.object(owners, "printer_owner", lambda *_: None),
                  unittest.mock.patch.object(owners, "CLAIMS", Path("/nonexistent"))):
        patch.start()
        unittest.addModuleCleanup(patch.stop)


def fake_session(tree=None, control=None) -> session.Session:
    """A Session on a tree that need not exist, its printer's socket already found (`control`): no printer is
    looked for or started."""
    s = session.Session(
        tree if tree is not None else types.SimpleNamespace(build="b", target="t"))
    s._control = control
    return s


class WaitForDropped(unittest.TestCase):
    """A printer that dropped lines for this connection: wait-for fails (exit 5) instead of waiting."""

    def test_a_dropped_event_ends_the_wait_with_exit_5(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "control.sock"
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(path))
            server.listen(1)

            def printer():
                conn, _ = server.accept()
                with conn:
                    conn.recv(65536)   # the subscribe
                    log = {"cmd": "log", "recv_time": "t", "channel": 0, "file": "f.cpp", "line": 1,
                           "function": "f", "level": "info", "uc_time_ns": 1, "message": "other",
                           "module": "", "seq": 0}
                    lines = [{"cmd": "subscribe"}, log,
                             {"cmd": "dropped", "lines": 7}]
                    conn.sendall(
                        "".join(json.dumps(x) + "\n" for x in lines).encode())
                    conn.recv(1)   # until the client closes

            thread = threading.Thread(target=printer, daemon=True)
            thread.start()
            # the timeout is no pass condition: far past ctest's, which is the hang guard
            args = types.SimpleNamespace(build="b", target="t", regex="never", timeout=1e6,
                                         from_now=True, from_start=False, module=None,
                                         not_module=None, width=200, last=5)
            out = io.StringIO()
            err = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                    self.assertRaises(SystemExit) as exit_:
                commands.wait_for(fake_session(control=path), args)
            self.assertEqual(exit_.exception.code, 5)
            self.assertIn("7 lines dropped for this client", out.getvalue())
            # a caller acts only after this line (scenario harnesses: no race with what it waits for)
            self.assertEqual(err.getvalue().splitlines()
                             [0], "wait-for: subscribed")
            server.close()


class WaitForHalt(unittest.TestCase):
    """A halt message (kind "halt") ends wait-for with exit 3, whatever its text says; a plain error whose text starts
    with "core halted" does not."""

    def test_the_kind_ends_the_wait_not_the_text(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "control.sock"
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(path))
            server.listen(1)

            def printer():
                conn, _ = server.accept()
                with conn:
                    conn.recv(65536)   # the subscribe
                    lines = [{"cmd": "subscribe"},
                             {"cmd": "message", "time": "t", "level": "error",
                              "text": "core halted: a plain error that only says so"},
                             {"cmd": "message", "time": "t", "level": "error", "kind": "halt",
                              "text": "pc=0x10000124 (a halt whatever its text)"}]
                    conn.sendall(
                        "".join(json.dumps(x) + "\n" for x in lines).encode())
                    conn.recv(1)   # until the client closes

            thread = threading.Thread(target=printer, daemon=True)
            thread.start()
            args = types.SimpleNamespace(build="b", target="t", regex="never", timeout=1e6,
                                         from_now=True, from_start=False, module=None,
                                         not_module=None, width=200, last=5)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as exit_:
                commands.wait_for(fake_session(control=path), args)
            self.assertEqual(exit_.exception.code, 3)
            self.assertEqual(out.getvalue().splitlines()[0],
                             "CORE HALTED while waiting for /never/: pc=0x10000124 (a halt whatever its text)")
            server.close()


class MetricsDropped(unittest.TestCase):
    """A printer that dropped samples for this connection: metrics notes it and goes on (a rate is only short)."""

    def test_a_dropped_event_is_noted_and_the_stream_goes_on(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "control.sock"
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(path))
            server.listen(1)

            def metric(value, time_):
                return {"cmd": "metric", "name": "a", "scope": "s", "unit": "mm", "time": time_, "value": value,
                        "display_value": value, "display_unit": "mm", "decimals": 0}

            def printer_side():
                conn, _ = server.accept()
                with conn:
                    conn.recv(65536)   # the subscribe
                    lines = [{"cmd": "subscribe"}, metric(1, 0.5),
                             {"cmd": "dropped", "lines": 3}, metric(2, 0.75)]
                    conn.sendall(
                        "".join(json.dumps(x) + "\n" for x in lines).encode())
                    conn.recv(1)   # until the client closes

            thread = threading.Thread(target=printer_side, daemon=True)
            thread.start()
            # the --until sample ends it; the seconds are no pass condition (ctest's timeout is the hang guard)
            args = types.SimpleNamespace(
                build="b", target="t", seconds=1e6, name=None, raw=True, until="a >= 2")
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                commands.metrics(fake_session(control=path), args)
            server.close()
            self.assertEqual(out.getvalue().splitlines(), [
                f"{0.5:12.6f} s  {uc_log_client.metric_key(metric(1, 0.5))} = 1 mm",
                f"{0.75:12.6f} s  {uc_log_client.metric_key(metric(2, 0.75))} = 2 mm",
                f"{uc_log_client.metric_key(metric(2, 0.75))} = 2 mm at 0.750000 s (uc_time)"])
            self.assertIn("3 samples dropped for this client", err.getvalue())
            self.assertIn(
                "--until: s::a compared in mm, the unit it is shown in", err.getvalue())


class MetricsUnits(unittest.TestCase):
    """metrics in the unit each metric is shown in: a fake printer streams uc_log's golden metric samples (an integer
    firmware's c℃, mA s, µs, a scaled gain, mA x a 48 MHz tick) and answers `unit` requests with the golden
    transcript's answers - the summary, --until with a unit, without one, and in a unit of another quantity."""

    GOLDEN = HERE.parent / "uc_log" / "doc" / "control_protocol"

    def setUp(self):
        streams = [json.loads(l) for l in (
            self.GOLDEN / "stream.jsonl").read_text(encoding="utf-8").splitlines()]
        self.samples = [e for e in next(x for x in streams if x["name"] == "messages_metrics")["events"]
                        if e["cmd"] == "metric"]
        transcript = [json.loads(l) for l in (self.GOLDEN / "transcript.jsonl").read_text(
            encoding="utf-8").splitlines()]
        self.units = {x["answer"]["unit"]: x["answer"]
                      for x in transcript if x["answer"]["cmd"] == "unit"}
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "control.sock"
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(self.path))
        self.server.listen(4)
        threading.Thread(target=self.serve, daemon=True).start()

    def tearDown(self):
        self.server.close()
        self.dir.cleanup()

    def serve(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self.answer, args=(
                conn,), daemon=True).start()

    def answer(self, conn):
        with conn, conn.makefile("r", encoding="utf-8") as lines:
            for line in lines:
                req = json.loads(line)
                if req["cmd"] == "subscribe":
                    out = [{"cmd": "subscribe"}] + self.samples
                elif req["cmd"] == "unit":
                    # a unit the golden lacks: a KeyError, the test fails
                    out = [self.units[req["unit"]]]
                else:
                    out = [{"cmd": "error", "error": "not in this fake"}]
                conn.sendall(
                    "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in out).encode())

    def run_metrics(self, until=None, seconds=1e6):
        args = types.SimpleNamespace(
            build="b", target="t", seconds=seconds, name=None, raw=False, until=until)
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                commands.metrics(fake_session(control=self.path), args)
            except SystemExit as e:
                code = e.code
        return code, out.getvalue().splitlines(), err.getvalue()

    def test_until_in_another_unit_of_the_quantity(self):
        code, out, err = self.run_metrics("er2Owed >= 100000 mA s")
        self.assertEqual(code, 0)
        self.assertEqual(
            out, ["heater::er2Owed = 160.000 A·s (sent 160000 mA s) at 2.100000 s (uc_time)"])
        self.assertIn(
            "--until: 100000 mA s is 100 A·s, the unit heater::er2Owed is shown in, sent in mA s", err)

    def test_until_in_the_shown_unit(self):
        code, out, err = self.run_metrics("tip >= 300 °C")
        self.assertEqual((code, out), (0, [
                         "heater::tip = 312.50 °C (sent 31250 c℃) at 2.100000 s (uc_time)"]))
        self.assertNotIn(
            "--until: 300", err, "the shown unit itself: nothing converted, nothing said")
        code, out, _ = self.run_metrics("charge >= 160 A·s")
        self.assertEqual(code, 0, "mA x a 48 MHz tick against A·s")
        self.assertEqual(out, ["heater::charge = 160.000000 A·s (sent 7680000000000 (1/48 × 10⁻⁶ s) mA) at 2.100000 s "
                               "(uc_time)"], "the number as sent whole, not 7.68e+12")

    def test_until_without_a_unit_says_which(self):
        code, out, err = self.run_metrics("kp > 2")
        self.assertEqual((code, out[0][:22]), (0, "heater::kp = 2.500 1/°"))
        self.assertIn(
            "--until: heater::kp compared in 1/°C, the unit it is shown in, sent in (10⁻³ 1/℃)", err)

    def test_until_in_a_unit_of_another_quantity_dies(self):
        code, out, err = self.run_metrics("er2Owed >= 5 mV")
        self.assertEqual((code, out), (1, []))
        self.assertIn(
            "'mV' is no unit of heater::er2Owed (shown in A·s, sent in mA s)", err)

    def test_a_sample_without_its_shown_value_is_malformed(self):
        for sample in self.samples:
            del sample["display_value"]
        code, out, err = self.run_metrics("tip >= 300 °C")
        self.assertEqual((code, out), (1, []))
        self.assertIn("the printer's metric event lacks display_value", err)

    def test_summary_in_the_shown_units(self):
        code, out, _ = self.run_metrics(seconds=0.5)
        self.assertEqual(code, 0)
        rows = {line.split()[0]: line for line in out}
        self.assertIn("[ °C] n=1     rate=-       min=312.50 mean=312.50 max=312.50 last=312.50  (sent in c℃)",
                      rows["heater::tip"])
        self.assertIn(
            "min=160.000 mean=160.000 max=160.000 last=160.000  (sent in mA s)", rows["heater::er2Owed"])
        self.assertIn("[ µs] n=1", rows["adc::isr"])
        self.assertNotIn("sent in", rows["adc::isr"], "sent as shown: no note")
        self.assertIn("[half-cycles] n=1", rows["heater::cycles"])


class PrinterGdbStub(unittest.TestCase):
    """snapshot under a printer: gdb's remote protocol answered from the printer's registers and reads."""

    def exchange(self, packets: list[str]) -> list[str]:
        ours, theirs = socket.socketpair()
        memory = {0x20000000 + i: i & 0xFF for i in range(64)}
        regs = list(range(0x100, 0x111))
        thread = threading.Thread(target=gdb_stub.serve_gdb, args=(
            theirs, regs,
            lambda a, n: bytes(memory[a + i] for i in range(n)) if all(a + i in memory for i in range(n))
            else None))
        thread.start()
        replies = []
        with ours:
            for p in packets:
                ours.sendall(gdb_stub.gdb_packet(p))
                data = b""
                while not (data.count(b"#") and len(data) >= data.rindex(b"#") + 3):
                    data += ours.recv(65536)
                body = data[data.index(b"$") + 1:data.rindex(b"#")].decode()
                self.assertEqual(data[:1], b"+", "every packet acknowledged")
                replies.append(body)
        thread.join()
        theirs.close()
        return replies

    def test_registers_memory_target_description_and_detach(self):
        g, p15, p16, m, bad, xml, d = self.exchange(
            ["g", "pf", "p10", "m20000004,4", "m30000000,4", "qXfer:features:read:target.xml:0,fff", "D"])
        self.assertEqual(len(g), 17 * 8)
        self.assertEqual(g[:8], "00010000")
        self.assertEqual(p15, (0x10F).to_bytes(4, "little").hex(), "pc")
        self.assertEqual(p16, (0x110).to_bytes(4, "little").hex(), "xpsr")
        self.assertEqual(m, "04050607")
        self.assertEqual(
            bad, "E01", "an unreadable address is an error, not zeros")
        self.assertTrue(xml.startswith("l<?xml")
                        and "org.gnu.gdb.arm.m-profile" in xml)
        self.assertEqual(d, "OK")


def load_in_gdb():
    """in_gdb.py as gdb loads it: a top-level module, not a package member."""
    path = HERE / "kvasir_bench_lib" / "in_gdb.py"
    spec_ = importlib.util.spec_from_file_location("in_gdb", path)
    assert spec_ is not None and spec_.loader is not None
    module = importlib.util.module_from_spec(spec_)
    spec_.loader.exec_module(module)
    return module, path


class GdbSide(unittest.TestCase):
    """The snapshot's print formats, now plain functions in in_gdb.py: the text of the %-format strings the gdb
    script had before (copied here as the oracle), apart from the name form (cxx_names)."""

    def setUp(self):
        self.in_gdb, self.path = load_in_gdb()

    def test_mode_like_the_old_script(self):
        def old(xpsr):
            xpsr &= 0x1ff
            return "thread" if xpsr == 0 else "exception %d (%s)" % (
                xpsr, {3: "HardFault", 15: "SysTick"}.get(xpsr, "IRQ %d" % (xpsr - 16)))
        for xpsr in (0x61000000, 0x61000003, 0x0100000F, 0x01000010, 0x0100002A, 0x1FF):
            self.assertEqual(self.in_gdb.mode_text(xpsr), old(xpsr), hex(xpsr))

    def test_frame_and_variable_lines_like_the_old_script(self):
        root = "/src/work/"
        self.assertEqual(self.in_gdb.frame_line(3, "main", "/src/work/fw/src/main.cpp", 42, root),
                         "#%-2d %s  %s:%s" % (3, "main", "fw/src/main.cpp", 42))
        self.assertEqual(self.in_gdb.frame_line(
            12, None, "?", 0, ""), "#12 ?  ?:0")
        self.assertEqual(self.in_gdb.frame_line(0, "a::B<int>::f(int)", "/x/a.hpp", 7, root),
                         "#0  a::B<>::f()  /x/a.hpp:7")
        for name, size, raw in (("Kvasir::x", 4, (0x1234).to_bytes(4, "little")), ("y" * 80, 2, b"\x01\x00"),
                                ("buffer", 16, bytes(range(16)))):
            value = int.from_bytes(raw, "little")
            self.assertEqual(self.in_gdb.var_line(name, size, raw),
                             "%s = %s" % (name[:70], "%d (0x%x)" % (value, value) if size <= 8 else raw.hex(" ")))

    def test_no_relative_import(self):
        self.assertNotRegex(self.path.read_text(
        ), r"(?m)^\s*from \.", "inside gdb it is no package member")

    def test_the_gdb_command_line_imports_it_without_bytecode(self):
        ex = gdb_stub.gdb_python("snapshot", Path("/tmp/x/job.json"))
        self.assertEqual(ex[0::2], ["-ex", "-ex"])
        self.assertIn("sys.dont_write_bytecode = True", ex[1])
        self.assertIn(str(HERE), ex[1], "tools/, for cxx_names")
        self.assertEqual(
            ex[3], "python import in_gdb; in_gdb.snapshot('/tmp/x/job.json')")

    def test_typed_in_a_real_gdb(self):
        elf = OPTIONS.gdb_elf
        if elf is None:
            self.skipTest(
                "--gdb-elf <an ELF> runs peek --typed's decoder in a real gdb (no target, no probe)")
        if gdb_stub.arm_gdb() is None:
            self.skipTest("no gdb with Python and ARM support")
        symbol = next(s for s in image.Image(elf).objects if 4 <= s.size <= 64)
        text, = gdb_stub.decode_typed(types.SimpleNamespace(
            elf=elf), [(symbol.address, bytes(symbol.size))])
        self.assertIsNotNone(text, symbol.name)


class Sampled(unittest.TestCase):
    """profile's samples: the printer's `sample` answers added up."""
    GOLDEN = HERE.parent / "uc_log" / "doc" / \
        "control_protocol" / "transcript.jsonl"

    def setUp(self):
        self.answers = {x["name"]: x["answer"] for x in (
            json.loads(l) for l in self.GOLDEN.read_text(encoding="utf-8").splitlines())}

    def test_durations(self):
        self.assertEqual(profiling.sample_durations(10, 600_000), [10_000])
        self.assertEqual(profiling.sample_durations(0.0004, 600_000), [1])
        self.assertEqual(profiling.sample_durations(
            1500, 600_000), [600_000, 600_000, 300_000])
        self.assertEqual(profiling.sample_durations(
            1200, 600_000), [600_000, 600_000])

    def test_one_answer(self):
        got = profiling.sampled([self.answers["sample"]], None)
        self.assertEqual(dict(got.counts), {
                         0x10000100: 300, 0x10000200: 500, 0x10000300: 100, 0x10000400: 100})
        self.assertEqual((got.samples, got.none, got.uncounted, got.unlisted, got.failed, got.seconds),
                         (1100, 100, 0, 0, 0, 0.02))
        self.assertEqual(profiling.sampled_line(got, 0),
                         "1000 samples over 0.02 s (50,000/s), 100 without a PC (0xFFFFFFFF)")

    def test_answers_add_up(self):
        got = profiling.sampled(
            [self.answers["sample"], self.answers["sample"]], 0)
        self.assertEqual((got.counts[0x10000200], got.samples,
                         got.none, got.seconds), (1000, 2200, 200, 0.04))

    def test_one_core_of_two(self):
        got = profiling.sampled([self.answers["sample_two_cores"]], 1)
        self.assertEqual(
            (sorted(got.counts)[0], got.samples, got.seconds), (0x10001100, 1100, 0.05))

    def test_a_core_that_is_not_there(self):
        for answers, core in (([self.answers["sample_two_cores"]], None), ([self.answers["sample"]], 1)):
            with self.subTest(core=core), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                profiling.sampled(answers, core)

    def test_a_list_cut_short(self):
        got = profiling.sampled([self.answers["sample_top"]], 0)
        self.assertEqual((dict(got.counts), got.samples, got.unlisted), ({
                         0x10000200: 500, 0x10000100: 300}, 1100, 200))
        self.assertEqual(profiling.sampled_line(got, 0),
                         "800 samples over 0.02 s (40,000/s), 100 without a PC (0xFFFFFFFF), "
                         "200 at addresses the printer's answer left out")

    def test_what_is_not_ranked_is_said(self):
        got = profiling.Sampled(collections.Counter(
            {0x100: 6}), 14, 3, 2, 2, 1, 0.0)
        self.assertEqual(profiling.sampled_line(got, 4),
                         "6 samples over 0 s, 3 without a PC (0xFFFFFFFF), 2 the probe or the printer had no room "
                         "to count, 2 at addresses the printer's answer left out, 1 reads the target did not answer, "
                         "4 outside the ELF's code")


class Profile(unittest.TestCase):
    def test_mangled_names_behind_prefixes(self):
        armtc.first(self, "llvm-cxxfilt", "c++filt")   # the demangler
        short = profiling.short_function_names(
            {"", "main", "_ZN6Kvasir4Test3runILi3EEEvi", "__Thumbv7ABSLongThunk__ZN6Kvasir4Test3runEv",
             ".Lswitch.table._ZNK6Kvasir3Foo3barEv"})
        self.assertEqual(short[""], "??")
        self.assertEqual(short["main"], "main")
        self.assertEqual(
            short["_ZN6Kvasir4Test3runILi3EEEvi"], "void Kvasir::Test::run<>()")
        self.assertEqual(short["__Thumbv7ABSLongThunk__ZN6Kvasir4Test3runEv"],
                         "__Thumbv7ABSLongThunk_Kvasir::Test::run()")
        self.assertEqual(short[".Lswitch.table._ZNK6Kvasir3Foo3barEv"],
                         ".Lswitch.table.Kvasir::Foo::bar() const")

    def test_same_file_name_in_two_folders(self):
        frames = {0x100: [{"FunctionName": "f()", "FileName": "/s/I2C/Device.hpp", "Line": 3}],
                  0x200: [{"FunctionName": "g()", "FileName": "/s/SPI/Device.hpp", "Line": 3}]}
        ranked = profiling.rank_samples({0x100: 1, 0x200: 1}, frames, top=5)
        self.assertEqual(sorted(name for _, name in ranked["line"]), [
                         "I2C/Device.hpp:3", "SPI/Device.hpp:3"])

    def test_ranking(self):
        frames = {
            0x100: [{"FunctionName": "leaf<int>()", "FileName": "/x/Engine.hpp", "Line": 10},
                    {"FunctionName": "outer()", "FileName": "/x/Device.hpp", "Line": 5}],
            0x200: [{"FunctionName": "outer()", "FileName": "/x/Device.hpp", "Line": 7}],
        }
        ranked = profiling.rank_samples(
            {0x100: 3, 0x200: 1, 0x300: 4}, frames, top=5)
        self.assertEqual(ranked["self"], [(50.0, "??"),
                         (37.5, "leaf<>()"), (12.5, "outer()")])
        # once per function on the inline stack
        self.assertIn((50.0, "outer()"), ranked["inclusive"])
        self.assertIn((37.5, "Engine.hpp:10"), ranked["line"])

    def test_outside_the_code_has_no_source_line(self):
        # a PC in the boot ROM (0xd8, core 1 parked): llvm-symbolizer still gives it the line of whatever the debug
        # info covers there (compiler-rt's addsf3.S:259 seen) - it is outside the ELF's code and says so
        frames = {0x100: [{"FunctionName": "main", "FileName": "/x/main.cpp", "Line": 4}],
                  0xd8: [{"FunctionName": "__addsf3", "FileName": "/l/addsf3.S", "Line": 259}]}
        ranked = profiling.rank_samples({0x100: 1, 0xd8: 3}, frames, top=5,
                                        is_code=lambda a: a == 0x100)
        self.assertEqual(ranked["self"], [
                         (75.0, profiling.OUTSIDE), (25.0, "main")])
        self.assertEqual(ranked["line"], [
                         (75.0, profiling.OUTSIDE), (25.0, "main.cpp:4")])
        self.assertEqual(ranked["inclusive"], [
                         (75.0, profiling.OUTSIDE), (25.0, "main")])

    NM = ("10000100 00000004 T std::optional<unsigned short>::has_value() const\n"
          "10000100 00000004 t FPBits<float>::is_neg() const\n"
          "10000100 00000004 t std::optional<bool>::has_value() const\n"
          "10000200 00000010 T outer()\n"
          "20000000 00000004 B a_variable\n")

    def table(self):
        return image.function_table(self.NM)

    def test_folded_bodies_are_one_symbol_with_every_name(self):
        table = self.table()
        self.assertEqual([start for start, _, _ in table],
                         [0x10000100, 0x10000200])
        self.assertEqual(len(table[0][2]), 3)

    def test_an_address_belongs_to_the_body_it_lies_in(self):
        table = self.table()
        self.assertEqual(profiling.symbol_at(table, 0x10000102)[0], 0x10000100)
        self.assertEqual(profiling.symbol_at(table, 0x1000020e)[0], 0x10000200)
        self.assertIsNone(profiling.symbol_at(
            table, 0x10000104))   # between the two
        self.assertIsNone(profiling.symbol_at(
            table, 0x20000000))   # data, not code

    def test_ranking_by_symbol_names_the_folded_body(self):
        ranked = profiling.rank_by_symbol(
            {0x10000100: 3, 0x10000102: 3, 0x10000204: 2}, self.table(), top=5)
        self.assertEqual(ranked[1], (25.0, "outer()"))
        self.assertAlmostEqual(ranked[0][0], 75.0)
        self.assertIn("[3 folded]", ranked[0][1])
        self.assertIn("is_neg", ranked[0][1])

    def test_a_zero_size_label_is_not_a_folded_function(self):
        nm_out = ("10000130 00000000 T _LINKER_INTERN_core1_vectors_end_\n"
                  "10000130 00012018 t main_body\n"
                  "10000400 00000000 T asm_stub\n")
        table = image.function_table(nm_out)
        self.assertEqual(
            table, [(0x10000130, 0x12018, ["main_body"]), (0x10000400, 0, ["asm_stub"])])
        self.assertEqual(profiling.symbol_name(
            profiling.symbol_at(table, 0x10000140)[1], {}), "main_body")
        self.assertEqual(profiling.symbol_at(
            table, 0x10000401)[1], ["asm_stub"])

    def test_the_table_is_read_mangled_and_only_hit_bodies_are_demangled(self):
        asked = []
        nm_out = ("10000100 00000004 T _ZNKSt8optionalItE9has_valueEv\n"
                  "10000100 00000004 t _ZNK6FPBitsIfE6is_negEv\n"
                  "10000200 00000010 T _Z5outerv\n"
                  "10000300 00000010 T _Z9never_hitv\n")
        table = image.Image(pathlib.Path("t.elf"),
                            run_nm=lambda elf, demangle: asked.append(demangle) or nm_out).functions
        self.assertEqual(asked, [False])
        short = profiling.symbol_names(table, [0x10000102, 0x10000204])
        self.assertNotIn("_Z9never_hitv", short)
        self.assertEqual(short["_Z5outerv"], "outer()")
        ranked = profiling.rank_by_symbol(
            {0x10000102: 1, 0x10000204: 3}, table, top=5, short=short)
        self.assertEqual(ranked[0], (75.0, "outer()"))
        self.assertIn("FPBits<>::is_neg()", ranked[1][1])
        self.assertIn("[2 folded]", ranked[1][1])


# uc_log's fixture target (tests/data/records) through the printer's `records` / `raise_panic` requests: the answers
# its control-protocol golden holds (doc/control_protocol/records_fixture.jsonl) - the texts below are written from them
FIXTURE = HERE.parent / "uc_log" / "tests" / "data" / "records"
RECORDS_FIXTURE = {x["name"]: x for x in map(json.loads, (HERE.parent / "uc_log" / "doc" / "control_protocol" /
                                                          "records_fixture.jsonl").read_text().splitlines())}


def fixture_answer(name: str) -> dict:
    """The printer's answer to the fixture case `name`."""
    return RECORDS_FIXTURE[name]["answer"]


# full_records' text before the record table (printed by that code on the records below)
GOLDEN_1 = [
    '  the fault record (the first of 2 since a boot line last reported one), core 2, Armv8-M, frameValid:',
    '    cfsr 0x00008200 (PRECISERR BFARVALID) hfsr 0x00000000 mmfar 0x00000000 bfar 0x40000000 icsr 0x00000000',
    '    faulting pc 0x10000124  f_10000124()  x.cpp:4',
    '    its lr      0x10000201  f_10000200()  x.cpp:0',
    '    r0=0x1 r1=0x0 r2=0x0 r3=0x0 r12=0x0 xpsr=0x0 r4=0x0 r5=0x0 r6=0x0 r7=0x0 r8=0x0 r9=0x0 r10=0x0 r11=0x0 exc_return=0x0 msp=0x0 psp=0x0 control=0x0 sp=0x20001f00',
    '    shcsr=0x0 icsr=0x0 sfsr=0x0 sfar=0x0 msplim=0x20000000 psplim=0x0',
    '  the stack snapshot: 16 bytes from 0x20001f00; the words that point into code:',
    '    0x20001f00 0x10000201  f_10000200()  x.cpp:0',
    '    0x20001f08 0x10000125  f_10000124()  x.cpp:4',
    '  the panic record (the first of 1 since a boot line last reported one): unhandled interrupt, exception 42 = IRQ 26, core 1, sp 0x20001e00, at 4294967301 us, raised by the call before 0x10000301  f_100002fe()  x.cpp:14',
]
GOLDEN_2 = [
    '  the fault record (the first of 2 since a boot line last reported one), core 0, Armv0-M, calleeSaved:',
    '    cfsr 0x00008200 (PRECISERR BFARVALID) hfsr 0x00000000 mmfar 0x00000000 bfar 0x40000000 icsr 0x00000000',
    '    no stacked frame (it was not pushed, or lies outside RAM)',
    '    r0=0x1 r1=0x0 r2=0x0 r3=0x0 r12=0x0 xpsr=0x0 r4=0x0 r5=0x0 r6=0x0 r7=0x0 r8=0x0 r9=0x0 r10=0x0 r11=0x0 exc_return=0x0 msp=0x0 psp=0x0 control=0x0 sp=0x20001f00',
    '    shcsr=0x0 icsr=0x0 sfsr=0x0 sfar=0x0 msplim=0x20000000 psplim=0x0',
    '  the stack snapshot: 16 bytes from 0x20001f00; the words that point into code:',
    '    0x20001f00 0x10000201  f_10000200()  x.cpp:0',
    '    0x20001f08 0x10000125  f_10000124()  x.cpp:4',
    '  the panic record (the first of 1 since a boot line last reported one): check failed, detail 3, core 1, sp 0x20001e00, at 1234 us, raised by the call before 0x10000301  f_100002fe()  x.cpp:14',
]
GOLDEN_3 = [
    '  the fault record (lastFault) is empty or not valid: no fault since a boot line reported one',
    '  the panic record (the first of 1 since a boot line last reported one): abort, core 1, sp 0x20001e00, time 0 (no counter, or it did not run), no program site',
]
GOLDEN_4 = [
    '  the fault record (lastFault) is empty or not valid: no fault since a boot line reported one',
    '  the panic record (the first of 1 since a boot line last reported one): cause 99, core 1, sp 0x20001e00, at 1234 us, raised by the call before 0x10000301  f_100002fe()  x.cpp:14',
]
GOLDEN_5 = [
    '  the fault record (lastFault) is empty or not valid: no fault since a boot line reported one',
    '  the panic record (lastPanic) is empty or not valid: no panic since a boot line reported one',
]


class FullRecordsText(unittest.TestCase):
    """`crash`'s text for the crash records, pinned before the printer became their one decoder: the same records,
    now in uc_log's fixture target (crash_golden_N), give the same text from the printer's answer."""

    def lines(self, case):
        s = types.SimpleNamespace(tree=None, image=types.SimpleNamespace(
            is_code=lambda a: 0x10000000 <= a < 0x10010000))
        out = io.StringIO()
        with unittest.mock.patch.object(records, "addr2line",
                                        lambda tree, addrs: {a: f"f_{a:x}()  x.cpp:{a & 0xf}" for a in addrs}), \
                contextlib.redirect_stdout(out):
            records.full_records(s, fixture_answer(case))
        return out.getvalue().splitlines()

    def test_a_fault_with_its_frame_the_snapshot_and_an_unhandled_interrupt(self):
        self.assertEqual(self.lines("crash_golden_1"), GOLDEN_1)

    def test_a_fault_without_a_frame_and_a_panic_with_a_detail(self):
        self.assertEqual(self.lines("crash_golden_2"), GOLDEN_2)

    def test_a_panic_without_a_program_site_and_no_fault(self):
        self.assertEqual(self.lines("crash_golden_3"), GOLDEN_3)

    def test_empty_records_and_a_cause_past_the_table(self):
        self.assertEqual(self.lines("crash_golden_4"), GOLDEN_4)
        self.assertEqual(self.lines("records_crash_health_empty"), GOLDEN_5)
        self.assertEqual(self.lines("records_crash_health_no_symbols"), [
        ], "an image without the records says nothing")


class PanicCommand(unittest.TestCase):
    """`panic` asks the printer to make the core call Kvasir::Panic::raise(cause): its raise_panic request, the
    cause as typed (the printer knows the names and lists them in its error)."""

    def run_panic(self, cause):
        sent = []
        s = fake_session(control=pathlib.Path("sock"))
        s.ask = lambda req, timeout=None: sent.append(
            req) or {"cmd": "raise_panic"}
        with unittest.mock.patch.object(printer, "set_mark"), contextlib.redirect_stdout(io.StringIO()):
            commands.panic(s, types.SimpleNamespace(cause=cause))
        return sent

    def test_the_request(self):
        self.assertEqual(self.run_panic("check-failed"),
                         [{"cmd": "raise_panic", "cause": "check-failed"}])
        self.assertEqual(self.run_panic("stack overflow"), [
                         {"cmd": "raise_panic", "cause": "stack overflow"}])

    def test_an_unknown_cause_is_the_printer_s_error(self):
        error = fixture_answer("raise_panic_unknown_cause")["error"]
        self.assertIn("check-failed", error)
        self.assertIn("user", error)


class MapCheck(unittest.TestCase):
    """A records answer is decoded with the printer's map: it must be this tree's (another target's printer would
    decode any address as plausibly), and no --stale-ok gets past that."""

    def session(self, build, path):
        tree = trees.Tree.__new__(trees.Tree)
        tree.build, tree.target, tree.cache = Path(build), "t", ""
        Path(build, "t.printer_args").write_text(
            "--device\nD\n--map_file\nt.map\n")
        s = fake_session(tree, control=pathlib.Path("sock"))
        s.ask = lambda req, timeout=None: {
            "cmd": "records", "map": {"path": str(path), "generation": 3}}
        return s

    def test_the_tree_s_map_passes(self):
        with tempfile.TemporaryDirectory() as b:
            self.assertEqual(self.session(
                b, Path(b) / "t.map").records(["crash"])["map"]["generation"], 3)

    def test_another_map_dies(self):
        with tempfile.TemporaryDirectory() as b, contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as e:
                self.session(b, Path(b) / "other.map").records(["crash"])
        self.assertEqual(e.exception.code, 1)
        self.assertIn("not this tree's map", err.getvalue())


class ResetLine(unittest.TestCase):
    """`reset --line` asks the printer for a reset through the probe's reset pin ("line": true)."""

    def test_request(self):
        self.assertEqual(uc_log_client.req_reset(), {"cmd": "reset"})
        self.assertEqual(uc_log_client.req_reset(line=True),
                         {"cmd": "reset", "line": True})

    def test_reset_sends_line(self):
        sent = []
        args = types.SimpleNamespace(
            build="b", target="t", confirm=False, line=True)
        with unittest.mock.patch.object(printer, "need_ram_image_printer"), \
                unittest.mock.patch.object(printer, "set_mark"), \
                unittest.mock.patch.object(printer, "firmware_line", return_value=""), \
                unittest.mock.patch.object(commands, "request", side_effect=lambda c, r, **_: sent.append(r) or {}), \
                contextlib.redirect_stdout(io.StringIO()):
            commands.reset(fake_session(types.SimpleNamespace(
                probe_text="probe 'any'", changes=None), control="sock"), args)
        self.assertEqual(sent, [{"cmd": "reset", "line": True}])


class TreeSettings(unittest.TestCase):
    """The target's printer options come from the tree's <target>.printer_args, one argument a line."""

    def tree(self, build, cache="", args=("--device", "D")):
        tree = trees.Tree.__new__(trees.Tree)
        tree.build, tree.target, tree.cache = Path(build), "t", cache
        if args is not None:
            Path(build, "t.printer_args").write_text(
                "".join(f"{a}\n" for a in args))
        return tree

    def test_one_argument_a_line_values_with_spaces_and_empty_ones(self):
        with tempfile.TemporaryDirectory() as b:
            tree = self.tree(b, args=("--device", "RP2350_M33_0", "--speed", "4000", "--probe", "Base Probe",
                                      "--stall_recovery", "w4 0x1 0x2", "--stall_recovery", "w4 0x3 0x4",
                                      "--log_filter", ""))
            self.assertEqual(tree._device(), "RP2350_M33_0")
            self.assertEqual(tree._arg_values("--speed"), ["4000"])
            self.assertEqual(tree._arg_values(
                "--stall_recovery"), ["w4 0x1 0x2", "w4 0x3 0x4"])
            self.assertEqual(tree._arg_values("--log_filter"), [""])
            self.assertEqual(tree._arg_values("--probe"), ["Base Probe"])
            self.assertEqual(tree._arg_values("--host"), [])

    def test_the_printer_command_is_the_file_with_the_bench_s_own_probe_and_log(self):
        with tempfile.TemporaryDirectory() as b:
            tree = self.tree(b, args=("--device", "D", "--speed", "4000", "--probe", "Old",
                                      "--pre_reset_command", "w4 0x5 0x6", "--ram_image"))
            tree.log_dir = Path(b, "log")
            tree.host, tree.probe = "", "New"
            cmd = tree.printer_command(Path("/p"))
            self.assertEqual(cmd, ["/p", "--device", "D", "--speed", "4000", "--pre_reset_command", "w4 0x5 0x6",
                                   "--ram_image", "--probe", "New", "--build_command", "true",
                                   "--log_dir", str(Path(b, "log")), "--disable_ui"])
            tree.host = "192.0.2.30"
            cmd = tree.printer_command(Path("/p"))
            self.assertIn("192.0.2.30", cmd)
            self.assertNotIn(
                "New", cmd, "a network J-Link instead of the USB probe")

    def test_a_tree_without_the_file_is_said(self):
        with tempfile.TemporaryDirectory() as b:
            tree = self.tree(b, args=None)
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                tree.printer_args()
            self.assertIn(
                f"no t.printer_args: run cmake {b} once", err.getvalue())


class DebugProbeTree(unittest.TestCase):
    """A tree configured for a Kvasir debug probe (KVASIR_DEBUG_PROBE): its printer options say so (`--backend probe`),
    and the bench's printer is started on that probe. --debug-probe names the probe for one call, whatever the tree
    says, and --jlink a J-Link."""

    def tree(self, build, args, cache="", debug_probe=None, jlink=None):
        Path(build, "CMakeCache.txt").write_text(cache)
        Path(build, "t.elf").write_text("")
        Path(build, "t.printer_args").write_text(
            "".join(f"{a}\n" for a in ("--device", "D", "--speed", "4000", *args)))
        tree = trees.Tree(build, "t", debug_probe, jlink=jlink)
        command = tree.printer_command(Path("/p"))
        self.assertEqual(
            command[:5], ["/p", "--device", "D", "--speed", "4000"])
        self.assertEqual(command[-5:], ["--build_command", "true",
                         "--log_dir", str(tree.log_dir), "--disable_ui"])
        return tree, command[5:-5]

    def test_a_probe_tree_s_printer_sits_on_the_tree_s_probe(self):
        for args, backend, text in (
                (("--backend", "probe", "--usb_probe", "any"), ["--backend", "probe", "--usb_probe", "any"],
                 "the Kvasir probe on USB"),
                (("--backend", "probe", "--usb_probe", "0BADF00D"), ["--backend", "probe", "--usb_probe", "0BADF00D"],
                 "Kvasir probe 0BADF00D on USB"),
                (("--host", "192.0.2.7", "--backend", "probe"), ["--host", "192.0.2.7", "--backend", "probe"],
                 "the Kvasir probe at 192.0.2.7"),
                (("--probe", "bench", "--backend", "probe"), ["--probe", "bench", "--backend", "probe"],
                 "Kvasir probe 'bench' (a search finds it)"),
                (("--backend", "probe"), ["--backend", "probe"], "the Kvasir probe a search finds")):
            with tempfile.TemporaryDirectory() as b:
                tree, command = self.tree(b, args)
            self.assertEqual(
                (tree.backend, command, tree.probe_text), ("probe", backend, text), args)

    def test_the_environment_names_no_probe_no_device_and_no_printer(self):
        """A variable left over in a shell changed which board a call means, without a word."""
        left_over = {"JLINK_PROBE": "Some J-Link", "JLINK_IP": "192.0.2.99", "JLINK_DEVICE": "E",
                     "UC_LOG_PRINTER_BIN": "/printer"}
        for args in (("--probe", "The Tree's"), ("--host", "192.0.2.10"), (),
                     ("--host", "192.0.2.7", "--backend", "probe"), ("--backend", "probe", "--usb_probe", "any")):
            for debug_probe in (None, "jlink", "usb"):
                with tempfile.TemporaryDirectory() as b:
                    said = []
                    for environment in ({}, left_over, dict.fromkeys(left_over, "")):
                        with unittest.mock.patch.dict(os.environ, environment, clear=True), \
                                contextlib.redirect_stderr(io.StringIO()) as err:
                            tree, command = self.tree(
                                b, args, "JLINK_PROBE:STRING=The Cache's\n", debug_probe)
                            said.append(
                                (command, tree.probe_text, tree.device, tree.printer_bin, err.getvalue()))
                    self.assertEqual(said, [said[0]] * 3, (args, debug_probe))

    def test_the_bench_s_code_reads_no_environment(self):
        for path in [*Path(kb.__file__).parent.glob("kvasir_bench_lib/*.py"), Path(kb.__file__),
                     Path(kb.__file__).with_name("kvasir_test.py")]:
            self.assertNotRegex(
                path.read_text(), r"\bos\.(environ|getenv)|\bimport environ", path.name)

    def test_a_j_link_tree_s_printer_sits_on_the_tree_s_j_link(self):
        with tempfile.TemporaryDirectory() as b:
            tree, command = self.tree(b, ("--probe", "Some J-Link"))
            self.assertEqual((tree.backend, tree.usb_probe, command, tree.probe_text),
                             ("jlink", "", ["--probe", "Some J-Link"], "probe 'Some J-Link'"))

    def test_a_j_link_named_for_one_call_whatever_the_tree_says(self):
        for args in (("--probe", "The Tree's"), ("--host", "192.0.2.10"), (),
                     ("--host", "192.0.2.7", "--backend", "probe"), ("--backend", "probe", "--usb_probe", "any")):
            with tempfile.TemporaryDirectory() as b:
                tree, command = self.tree(
                    b, args, "JLINK_IP:STRING=192.0.2.11\n", jlink="Some J-Link")
                self.assertEqual((tree.backend, tree.usb_probe, command, tree.probe_text),
                                 ("jlink", "", ["--probe", "Some J-Link"], "probe 'Some J-Link'"), args)
                tree, command = self.tree(
                    b, args, "JLINK_PROBE:STRING=The Cache's\n", jlink="ip:192.0.2.99")
                self.assertEqual((tree.backend, tree.usb_probe, command, tree.probe_text),
                                 ("jlink", "", ["--host", "192.0.2.99"], "J-Link 192.0.2.99"), args)

    def test_a_j_link_that_is_none_is_refused(self):
        for given, debug_probe, said in (
                ("", None, "--jlink '' names no J-Link; it is a nickname, a serial number or ip:<address>"),
                ("ip:", None, "--jlink 'ip:' names no J-Link"),
                ("Some J-Link", "usb",
                 "--jlink and --debug-probe name two probes: one call has one"),
                ("Some J-Link", "jlink", "--jlink and --debug-probe name two probes")):
            with tempfile.TemporaryDirectory() as b, contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as e:
                    self.tree(b, (), debug_probe=debug_probe, jlink=given)
            self.assertEqual(e.exception.code, 1, given)
            self.assertIn(said, err.getvalue())

    def test_one_call_s_probe_whatever_the_tree_says(self):
        for given, command in (("usb", ["--backend", "probe", "--usb_probe", "any"]),
                               ("usb:0badf00d", [
                                "--backend", "probe", "--usb_probe", "0BADF00D"]),
                               ("net", ["--backend", "probe"]),
                               ("net:bench", ["--probe",
                                "bench", "--backend", "probe"]),
                               ("host:192.0.2.7", [
                                "--host", "192.0.2.7", "--backend", "probe"]),
                               ("host:192.0.2.7:4000", [
                                "--host", "192.0.2.7:4000", "--backend", "probe"]),
                               ("host:[2001:db8::7]:4000", ["--host", "[2001:db8::7]:4000", "--backend", "probe"])):
            with tempfile.TemporaryDirectory() as b:
                # a J-Link tree: its J-Link does not reach the printer
                tree, got = self.tree(
                    b, ("--probe", "Some J-Link"), debug_probe=given)
                self.assertEqual((tree.backend, got),
                                 ("probe", command), given)
                # a probe tree on another probe
                _, got = self.tree(
                    b, ("--host", "192.0.2.1", "--backend", "probe"), debug_probe=given)
                self.assertEqual(got, command, given)

    def test_the_j_link_of_a_probe_tree(self):
        with tempfile.TemporaryDirectory() as b:
            tree, command = self.tree(b, ("--backend", "probe", "--usb_probe", "any"), debug_probe="jlink",
                                      cache="JLINK_PROBE:STRING=Some J-Link\nJLINK_IP:STRING=\n")
            self.assertEqual((tree.backend, tree.usb_probe, command),
                             ("jlink", "", ["--probe", "Some J-Link"]))
            _, command = self.tree(b, ("--backend", "probe", "--usb_probe", "any"), debug_probe="jlink",
                                   cache="JLINK_PROBE:STRING=Some J-Link\nJLINK_IP:STRING=192.0.2.9\n")
            self.assertEqual(command, ["--host", "192.0.2.9"])
            # in a J-Link tree it changes nothing
            _, command = self.tree(
                b, ("--probe", "Some J-Link"), debug_probe="jlink")
            self.assertEqual(command, ["--probe", "Some J-Link"])

    def test_a_value_that_names_no_probe_is_refused_with_the_forms(self):
        for given in ("", "usb:", "usb:12345", "usb:0BADF00DX", "net:", "host", "host:", "192.0.2.7", "probe"):
            with tempfile.TemporaryDirectory() as b:
                Path(b, "CMakeCache.txt").write_text("")
                Path(b, "t.elf").write_text("")
                Path(b, "t.printer_args").write_text("--device\nD\n")
                with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as e:
                    trees.Tree(b, "t", given)
            self.assertEqual(e.exception.code, 1, given)
            self.assertIn("names no Kvasir debug probe; it is one of: usb, usb:<serial, 8 hex digits>, net, "
                          "net:<name or serial>, host:<address>[:<port>], or jlink", err.getvalue(), given)

    def test_every_command_with_a_target_takes_the_options(self):
        parser = kb.build_parser()
        for words in (["flash", "b", "t"], ["printer", "start", "b", "t"], ["status", "b", "t"], ["status"]):
            args = parser.parse_args(words)
            self.assertEqual((args.debug_probe, args.jlink,
                             args.printer_bin), (None, None, None), words)
            args = parser.parse_args(
                [*words, "--debug-probe", "usb", "--printer-bin", "/p"])
            self.assertEqual(
                (args.debug_probe, args.printer_bin), ("usb", "/p"), words)
            self.assertEqual(parser.parse_args(
                [*words, "--jlink", "ip:192.0.2.9"]).jlink, "ip:192.0.2.9", words)
        seen = []
        cmd = session.Command(("x",), lambda s, a: None,
                              [], True, "x", None, False)
        with unittest.mock.patch.object(trees, "Tree", side_effect=lambda *a: seen.append(a) or types.SimpleNamespace(log_dir=Path("/nonexistent"))):
            session.run(cmd, types.SimpleNamespace(build="b", target="t", debug_probe="host:192.0.2.7", jlink="J",
                                                   printer_bin="/p"))
        self.assertEqual(seen, [("b", "t", "host:192.0.2.7", True, "J", "/p")])


class DebugProbeAfterARemainder(unittest.TestCase):
    """`coverage B T --debug-probe W` and `chip B T --debug-probe W xip`: the commands whose last argument takes the rest
    of the line (llvm-cov's arguments, the chip command's) still give the option to kvasir_bench - before, llvm-cov got
    it ("Unknown command line argument '--debug-probe'") and the call went through the tree's J-Link."""

    def parse(self, *argv):
        return kb.build_parser().parse_args(list(argv))

    def test_coverage(self):
        a = self.parse("coverage", "B", "t", "--debug-probe",
                       "host:192.0.2.7", "--", "-show-functions")
        self.assertEqual((a.debug_probe, a.llvm_cov),
                         ("host:192.0.2.7", ["--", "-show-functions"]))
        a = self.parse("coverage", "B", "t", "--debug-probe=net")
        self.assertEqual((a.debug_probe, a.llvm_cov), ("net", []))
        # after the `--`: llvm-cov's
        a = self.parse("coverage", "B", "t", "--debug-probe",
                       "usb", "--", "-x", "--debug-probe=y")
        self.assertEqual((a.debug_probe, a.llvm_cov),
                         ("usb", ["--", "-x", "--debug-probe=y"]))

    def test_chip_before_and_after_the_chip_command(self):
        for argv in (["--debug-probe", "usb", "xip", "--seconds", "2"], ["xip", "--seconds", "2", "--debug-probe", "usb"]):
            a = self.parse("chip", "B", "t", *argv)
            self.assertEqual((a.debug_probe, a.rest),
                             ("usb", ["xip", "--seconds", "2"]), argv)

    def test_a_j_link_and_a_printer(self):
        a = self.parse("chip", "B", "t", "xip", "--jlink=ip:192.0.2.9",
                       "--seconds", "2", "--printer-bin", "/p")
        self.assertEqual((a.jlink, a.printer_bin, a.rest),
                         ("ip:192.0.2.9", "/p", ["xip", "--seconds", "2"]))

    def test_given_twice_is_refused(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as e:
            self.parse("chip", "--debug-probe", "usb", "B",
                       "t", "xip", "--debug-probe", "net")
        self.assertEqual(e.exception.code, 2)


class DebugProbeShared(unittest.TestCase):
    """A Kvasir probe on the network takes several clients: a printer on it is no reason to refuse another one
    (another target's). On USB one program has the probe. And a Kvasir probe is no J-Link: neither holds the other."""

    def start(self, tree_args, running, debug_probe=None, on_usb=(("0BADF00D", "Kvasir probe", "1-2"),)):
        """printer start in a tree with those printer options beside the printers `running` (argv lists): the pid,
        or the refusal's text."""
        with tempfile.TemporaryDirectory() as b:
            Path(b, "CMakeCache.txt").write_text("")
            Path(b, "t.elf").write_text("")
            Path(b, "t.printer_args").write_text(
                "".join(f"{a}\n" for a in ("--device", "D", *tree_args)))
            started = []

            class Proc:
                pid = 7

                def __init__(self, cmd, **_kw):
                    started.append(cmd)

                def poll(self):
                    return None

            rows = [printer_row(100 + i, ["uc_log_printer", *argv, "--log_dir", f"/other/{i}"])
                    for i, argv in enumerate(running)]
            with unittest.mock.patch.object(subprocess, "run",
                                            lambda cmd, **_: subprocess.CompletedProcess(cmd, 0, "", "")), \
                    unittest.mock.patch.object(subprocess, "Popen", Proc), \
                    unittest.mock.patch.object(printer, "control_socket", return_value=None), \
                    unittest.mock.patch.object(printer, "printers", return_value=rows), \
                    unittest.mock.patch.object(printer, "debug_probes_on_usb", return_value=list(on_usb)), \
                    unittest.mock.patch.object(time, "sleep"), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                try:
                    return printer.start_printer(trees.Tree(b, "t", debug_probe, printer_bin=sys.executable)), started
                except SystemExit:
                    self.assertEqual(
                        started, [], "refused before anything is started")
                    return err.getvalue(), started

    def test_two_printers_on_one_network_probe(self):
        on_probe = ("--host", "192.0.2.7", "--backend", "probe")
        pid, started = self.start(on_probe, [on_probe])
        self.assertEqual(pid, 7)
        self.assertEqual(
            started[0][started[0].index("--host"):][:4], list(on_probe))
        for other in (("--backend", "probe"), ("--probe", "bench", "--backend", "probe")):
            self.assertEqual(self.start(on_probe, [other, other])[0], 7, other)
            self.assertEqual(self.start(other, [on_probe])[0], 7, other)

    def test_one_program_has_a_probe_on_usb(self):
        usb, named = ("--backend", "probe", "--usb_probe",
                      "any"), ("--backend", "probe", "--usb_probe", "0BADF00D")
        for mine, theirs in ((usb, usb), (usb, named), (named, usb), (named, named),
                             (named, ("--backend", "probe", "--usb_probe", "0badf00d"))):
            said, _ = self.start(mine, [theirs])
            self.assertIn(
                "is held by printer 100: uc_log_printer --backend probe --usb_probe", said, (mine, theirs))
            self.assertIn(
                "on USB one program has a Kvasir probe; over the network several printers share it", said)
        self.assertIn(
            "the Kvasir probe on USB is held by printer 100", self.start(usb, [usb])[0])
        self.assertIn("Kvasir probe 0BADF00D on USB is held by printer 100", self.start(
            named, [usb])[0])

    def test_another_probe_on_usb_is_another_probe(self):
        named = ("--backend", "probe", "--usb_probe", "0BADF00D")
        other = ("--backend", "probe", "--usb_probe", "12345678")
        two = (("0BADF00D", "Kvasir probe", "1-2"),
               ("12345678", "Kvasir probe", "1-3"))
        self.assertEqual(self.start(named, [other], on_usb=two)[0], 7)
        # "any" beside a named one with two probes there: which one it took is not in its argv - the printer says
        # itself when its probe is taken
        self.assertEqual(self.start(
            named, [("--backend", "probe", "--usb_probe", "any")], on_usb=two)[0], 7)

    def test_usb_and_network_are_two_ways_to_a_probe(self):
        usb, net = ("--backend", "probe", "--usb_probe",
                    "any"), ("--host", "192.0.2.7", "--backend", "probe")
        self.assertEqual(self.start(usb, [net])[0], 7)
        self.assertEqual(self.start(net, [usb])[0], 7)

    def test_a_debug_probe_and_a_j_link_do_not_hold_each_other(self):
        on_probe = ("--host", "192.0.2.7", "--backend", "probe")
        for jlink in (("--probe", "Some J-Link"), (), ("--host", "192.0.2.7")):
            self.assertEqual(self.start(on_probe, [jlink])[0], 7, jlink)
            self.assertEqual(self.start(jlink, [on_probe])[0], 7, jlink)
            self.assertEqual(self.start(
                jlink, [("--backend", "probe", "--usb_probe", "any")])[0], 7, jlink)
        # two J-Link printers are what they were
        self.assertIn("probe 'any' is held by printer 100",
                      self.start((), [()])[0])
        self.assertIn("the J-Link at 192.0.2.7 is held by printer 100",
                      self.start(("--host", "192.0.2.7"), [("--host", "192.0.2.7")])[0])

    def test_one_call_s_probe_is_the_one_checked(self):
        usb = ("--backend", "probe", "--usb_probe", "any")
        self.assertIn("the Kvasir probe on USB is held by printer 100",
                      self.start(("--probe", "Some J-Link"), [usb], debug_probe="usb")[0])
        self.assertEqual(self.start(
            usb, [usb], debug_probe="host:192.0.2.7")[0], 7)

    def test_printer_start_names_the_probe(self):
        for tree, text in ((types.SimpleNamespace(probe_text="the Kvasir probe at 192.0.2.7"), "the Kvasir probe at "),
                           (types.SimpleNamespace(probe_text="J-Link 192.0.2.30"), "J-Link 192.0.2.30")):
            tree.device, tree.log_dir = "D", Path("/log")
            with unittest.mock.patch.object(printer, "start_printer", return_value=7), \
                    unittest.mock.patch.object(printer, "control_socket", return_value=None), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                commands.printer_start(fake_session(
                    tree), types.SimpleNamespace(take_over=False))
            self.assertIn(f"printer 7 on {text}", out.getvalue())


class Cycle(unittest.TestCase):
    """`cycle`: build, flash through the target's printer, and a printer that stays. With none on the target one is
    started - after the headless printers of other targets that sit on the same probe FOR SURE are ended (a window
    is somebody's, and so is a printer whose probe the names do not tell)."""

    JLINKS = (("1001", "J-Link", "Some J-Link"), ("1002", "J-Link", "Another"))

    def cycle(self, tree_args, running, serving=None, no_build=False, jlinks=JLINKS,
              probes=(("0BADF00D", "", "1-2"),)):
        """What cycle did in a tree with those printer options beside the printers `running` ((argv, window) pairs)
        - the calls in order - and what it said. serving: the probe arguments of a printer that serves the target
        (True: the tree's); jlinks / probes: the J-Links and Kvasir probes on USB."""
        calls = []
        with tempfile.TemporaryDirectory() as b:
            Path(b, "CMakeCache.txt").write_text("")
            Path(b, "t.elf").write_text("")
            Path(b, "t.printer_args").write_text(
                "".join(f"{a}\n" for a in ("--device", "D", *tree_args)))
            tree = trees.Tree(b, "t")
            rows = [printer_row(100 + i, ["uc_log_printer", *argv, "--log_dir", f"/other/{i}",
                                          *([] if window else ["--disable_ui"])])
                    for i, (argv, window) in enumerate(running)]
            if serving is not None:
                rows.append(printer_row(200, ["uc_log_printer", *(tree_args if serving is True else serving),
                                              "--log_dir", str(tree.log_dir), "--disable_ui"]))
            args = types.SimpleNamespace(
                build=b, target="t", confirm=False, no_build=no_build)
            with unittest.mock.patch.object(printer, "printers", return_value=rows), \
                    unittest.mock.patch.object(printer, "debug_probes_on_usb", return_value=list(probes)), \
                    unittest.mock.patch.object(printer, "probes_on_usb", return_value=list(jlinks)), \
                    unittest.mock.patch.object(printer, "control_socket", return_value=None), \
                    unittest.mock.patch.object(printer, "stop_pid",
                                               side_effect=lambda pid: calls.append(("stop", pid)) or True), \
                    unittest.mock.patch.object(printer, "start_printer",
                                               side_effect=lambda t: calls.append(("start", t.target)) or 7), \
                    unittest.mock.patch.object(commands, "build_target",
                                               side_effect=lambda t: calls.append(("build", t.target))), \
                    unittest.mock.patch.object(commands, "flash",
                                               side_effect=lambda s, a: calls.append(("flash", a.no_build))), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                try:
                    commands.cycle(fake_session(tree), args)
                except SystemExit as e:
                    calls.append(("exit", e.code))
        return calls, err.getvalue()

    USB = ("--backend", "probe", "--usb_probe", "any")
    NET = ("--host", "192.0.2.7", "--backend", "probe")
    JLINK = ("--probe", "Some J-Link")

    def test_a_printer_is_started_and_stays_and_the_image_is_built_once(self):
        calls, said = self.cycle(self.USB, [])
        self.assertEqual(
            calls, [("build", "t"), ("start", "t"), ("flash", True)])
        self.assertIn(
            "started printer 7 on the Kvasir probe on USB for t; it stays", said)
        self.assertEqual(self.cycle(self.USB, [], no_build=True)[
                         0], [("start", "t"), ("flash", True)])

    def test_the_target_s_printer_is_used(self):
        for mine in (self.USB, self.NET, self.JLINK, ()):
            calls, said = self.cycle(mine, [(mine, True)], serving=True)
            self.assertEqual(
                calls, [("build", "t"), ("flash", True)], "nothing stopped, nothing started")
            self.assertEqual(said, "")

    def test_the_target_s_printer_on_another_probe_is_not_flashed_through(self):
        """The tree was pointed at another probe (or the call names one) while the target's printer stayed on the
        old one: found by its log directory it would take the image to the old probe's board and say "flashed"."""
        serial = ("--backend", "probe", "--usb_probe", "0BADF00D")
        for mine, theirs, text in (
                (self.NET, self.USB,
                 "serves t on the Kvasir probe on USB, and t is on the Kvasir probe at 192.0.2.7"),
                (self.USB, self.NET,
                 "serves t on the Kvasir probe at 192.0.2.7, and t is on the Kvasir probe on USB"),
                (serial, ("--backend", "probe", "--usb_probe", "12345678"),
                 "serves t on Kvasir probe 12345678 on USB, and t is on Kvasir probe 0BADF00D on USB"),
                (self.USB, self.JLINK,
                 "serves t on J-Link 'Some J-Link', and t is on the Kvasir probe on USB"),
                (self.JLINK, self.USB,
                 "serves t on the Kvasir probe on USB, and t is on probe 'Some J-Link'"),
                (self.JLINK, ("--probe", "Another"), "serves t on J-Link 'Another', and t is on probe 'Some J-Link'")):
            calls, said = self.cycle(mine, [], serving=theirs)
            self.assertEqual(calls, [("exit", 4)], (mine, theirs))
            self.assertIn(f"printer 200 {text} now", said)
            self.assertIn("Stop it first (kvasir_bench.py printer stop", said)

    def test_a_serving_printer_whose_probe_the_names_do_not_tell_is_used(self):
        serial = ("--backend", "probe", "--usb_probe", "0BADF00D")
        two = (("0BADF00D", "", "1-2"), ("12345678", "", "1-3"))
        for mine, theirs in ((self.USB, serial), (serial, self.USB), (self.JLINK, ()), ((), self.JLINK),
                             # its serial number
                             (self.JLINK, ("--probe", "1001")),
                             (self.NET, ("--host", "192.0.2.7:4000",
                              "--backend", "probe")),
                             (("--backend", "probe"), self.NET)):
            calls, said = self.cycle(mine, [], serving=theirs, probes=two)
            self.assertEqual(
                (calls, said), ([("build", "t"), ("flash", True)], ""), (mine, theirs))

    def test_headless_printers_of_other_targets_on_the_probe_are_ended_first(self):
        for mine in (self.USB, self.NET, self.JLINK):
            other = ("--host", "192.0.2.8", "--backend", "probe")
            calls, said = self.cycle(
                mine, [(mine, False), (other, False), (mine, False)])
            self.assertEqual(calls, [("build", "t"), ("stop", 100), ("stop", 102), ("start", "t"), ("flash", True)],
                             mine)
            self.assertIn(
                "stopped printer 100 (0): t replaces the image it decodes", said)
            self.assertNotIn("printer 101", said,
                             "another probe's printer is not touched")

    def test_another_board_s_printer_is_not_ended(self):
        """Two boards on two J-Links, a headless printer (a soak) on each: a cycle for one board ends its own."""
        calls, said = self.cycle(self.JLINK, [(("--probe", "Another"), False), (self.JLINK, False),
                                              (("--host", "192.0.2.30"), False)])
        self.assertEqual(
            calls, [("build", "t"), ("stop", 101), ("start", "t"), ("flash", True)])
        self.assertNotIn("printer 100", said)
        # the nickname and the serial number of one J-Link are one probe
        calls, _ = self.cycle(
            ("--probe", "1001"), [(self.JLINK, False), (("--probe", "1002"), False)])
        self.assertEqual(
            calls, [("build", "t"), ("stop", 100), ("start", "t"), ("flash", True)])
        # a network J-Link: the same address
        calls, _ = self.cycle(("--host", "192.0.2.30"), [(("--host", "192.0.2.30"), False),
                                                         (("--host", "192.0.2.31"), False), ((), False)])
        self.assertEqual(
            calls, [("build", "t"), ("stop", 100), ("start", "t"), ("flash", True)])

    def test_a_printer_that_may_be_another_board_s_refuses_and_nothing_is_stopped(self):
        """A tree that names no J-Link beside printers on two of them (and the other way round): which printer has
        this board the names do not tell. `printer start`'s wide answer - held - would end both."""
        for mine, running in (((), [(self.JLINK, False), (("--probe", "Another"), False)]),
                              (self.JLINK, [(self.JLINK, False), ((), False)]),
                              ((), [((), False)])):
            calls, said = self.cycle(mine, running)
            self.assertEqual(
                calls, [("build", "t"), ("exit", 4)], (mine, running))
            self.assertIn("one probe or two, their names do not tell", said)
            self.assertIn("nothing was stopped", said)
        # with one J-Link on USB "whichever is there" is that one
        calls, _ = self.cycle(
            (), [(self.JLINK, False), ((), False)], jlinks=self.JLINKS[:1])
        self.assertEqual(calls, [("build", "t"), ("stop", 100),
                         ("stop", 101), ("start", "t"), ("flash", True)])
        # two Kvasir probes on USB and a printer on "whichever"
        calls, said = self.cycle(self.USB, [(self.USB, False)],
                                 probes=(("0BADF00D", "", "1-2"), ("12345678", "", "1-3")))
        self.assertEqual(calls, [("build", "t"), ("exit", 4)])
        self.assertIn(
            "printer 100 sits on the Kvasir probe on USB and t is on the Kvasir probe on USB", said)

    def test_printers_on_the_network_that_may_be_other_probes_are_left(self):
        """On the network a probe takes several clients: a printer that may sit on this probe is not in the way, and
        one on USB is another way to it."""
        for mine, theirs in ((self.NET, ("--host", "192.0.2.7:4000", "--backend", "probe")),
                             (self.NET, ("--backend", "probe")), (self.NET, self.USB), (self.USB, self.NET)):
            calls, said = self.cycle(mine, [(theirs, False), (theirs, True)])
            self.assertEqual(
                calls, [("build", "t"), ("start", "t"), ("flash", True)], (mine, theirs))
            self.assertNotIn("printer 10", said)

    def test_a_window_that_has_the_probe_to_itself_refuses(self):
        for mine in (self.USB, self.JLINK):
            calls, said = self.cycle(mine, [(mine, False), (mine, True)])
            self.assertEqual(calls, [("build", "t"), ("exit", 4)],
                             "refused before the headless one is stopped")
            self.assertIn("is held by printer 101", said)
            self.assertIn(
                "it has a window - a `just log`, most likely: close it, or flash from it", said)
            self.assertIn("nothing was stopped", said)

    def test_a_window_on_a_network_probe_is_left_and_the_cycle_goes_on(self):
        calls, said = self.cycle(self.NET, [(self.NET, True)])
        self.assertEqual(
            calls, [("build", "t"), ("start", "t"), ("flash", True)])
        self.assertIn("printer 100 is another client of the Kvasir probe at 192.0.2.7 and has a window: left running",
                      said)

    def test_a_printer_that_does_not_end_stops_the_cycle(self):
        calls = []
        with tempfile.TemporaryDirectory() as b:
            Path(b, "CMakeCache.txt").write_text("")
            Path(b, "t.elf").write_text("")
            Path(b, "t.printer_args").write_text(
                "--device\nD\n--backend\nprobe\n--usb_probe\nany\n")
            tree = trees.Tree(b, "t")
            rows = [printer_row(
                100, ["uc_log_printer", *self.USB, "--log_dir", "/other", "--disable_ui"])]
            with unittest.mock.patch.object(printer, "printers", return_value=rows), \
                    unittest.mock.patch.object(printer, "debug_probes_on_usb", return_value=[]), \
                    unittest.mock.patch.object(printer, "control_socket", return_value=None), \
                    unittest.mock.patch.object(printer, "stop_pid", return_value=False), \
                    unittest.mock.patch.object(printer, "start_printer",
                                               side_effect=lambda t: calls.append("start")), \
                    unittest.mock.patch.object(commands, "build_target"), \
                    contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as e:
                commands.cycle(fake_session(tree), types.SimpleNamespace(
                    build=b, target="t", no_build=False))
        self.assertEqual((e.exception.code, calls), (1, []))
        self.assertIn(
            "printer 100 does not end (it has the Kvasir probe on USB)", err.getvalue())


class NeverBuilt(unittest.TestCase):
    """`flash` and `cycle` build the target first: one that is configured (its printer options are there) and was
    never built is a target like any other - `just cycle` of a new example in a probe tree stopped at "no target
    built here; build it first"."""

    def run_command(self, name, extra=(), configured=True, built=False, builds=True):
        calls = []
        cmd = next(c for c in session.REGISTRY if c.path == (name,))
        with tempfile.TemporaryDirectory() as b:
            Path(b, "CMakeCache.txt").write_text("")
            Path(b, "other.elf").write_text("")
            if configured:
                Path(b, "t.printer_args").write_text(
                    "--device\nD\n--backend\nprobe\n--usb_probe\nany\n")
            if built:
                Path(b, "t.elf").write_text("")

            def build(cmdline, **_):
                calls.append(("cmake", cmdline[-1]))
                if builds:
                    Path(b, "t.elf").write_text("")
                return subprocess.CompletedProcess(cmdline, 0, "", "")

            args = kb.build_parser().parse_args([name, b, "t", *extra])
            with unittest.mock.patch.object(subprocess, "run", build), \
                    unittest.mock.patch.object(printer, "printers", return_value=[]), \
                    unittest.mock.patch.object(printer, "debug_probes_on_usb", return_value=[]), \
                    unittest.mock.patch.object(printer, "control_socket", return_value=Path(b, "sock")), \
                    unittest.mock.patch.object(printer, "set_mark"), \
                    unittest.mock.patch.object(printer, "firmware_line", return_value="target running"), \
                    unittest.mock.patch.object(commands, "request",
                                               side_effect=lambda control, req, **_: calls.append(req["cmd"])), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                try:
                    session.run(cmd, args)
                except SystemExit as e:
                    calls.append(("exit", e.code))
        return calls, err.getvalue()

    def test_a_target_never_built_is_built_and_flashed(self):
        for name in ("cycle", "flash"):
            calls, said = self.run_command(name)
            self.assertEqual(
                calls, [("cmake", "t"), "flash"], f"{name}: {said}")

    def test_without_the_build_there_is_nothing_to_flash(self):
        for name in ("cycle", "flash"):
            calls, said = self.run_command(name, extra=["--no-build"])
            self.assertEqual(calls, [("exit", 1)], name)
            self.assertIn("no target 't' built in", said)
            self.assertIn("built here: other", said)

    def test_a_name_the_tree_does_not_know_lists_what_is_built(self):
        calls, said = self.run_command("cycle", configured=False)
        self.assertEqual(calls, [("exit", 1)])
        self.assertIn("no target 't' built in", said)

    def test_a_build_that_leaves_no_image_stops(self):
        calls, said = self.run_command("cycle", builds=False)
        self.assertEqual(calls, [("cmake", "t"), ("exit", 1)])
        self.assertIn("left no t.elf: t is no image", said)

    def test_every_other_command_needs_the_image(self):
        for name in ("reset", "ub", "log"):
            calls, said = self.run_command(name)
            self.assertEqual(calls, [("exit", 1)], name)
            self.assertIn("no target 't' built in", said)

    def test_a_built_target_is_what_it_was(self):
        self.assertEqual(self.run_command("cycle", built=True)
                         [0], [("cmake", "t"), "flash"])
        self.assertEqual(self.run_command(
            "flash", extra=["--no-build"], built=True)[0], ["flash"])


class FakeBoard:
    """A tree on the Kvasir probe at 192.0.2.7 whose target has a printer with a control socket that answers `status`
    (its log `seq` counts on) and what `answers` says to the rest; and /proc as `processes` tells it. Commands run
    through session.run, as from the command line, `as_` one of the processes."""

    # pid: (name, parent, session, terminal, start ticks)
    PROCESSES = {1: ("systemd", 0, 1, 0, 1),
                 500: ("fish", 1, 500, 34817, 50), 510: ("claude", 500, 510, 34817, 51),
                 511: ("bash", 510, 511, 0, 52), 512: ("python3", 511, 511, 0, 53),
                 600: ("fish", 1, 600, 34818, 60), 610: ("claude", 600, 610, 34818, 61),
                 611: ("bash", 610, 611, 0, 62),
                 700: ("fish", 1, 700, 34819, 70), 701: ("python3", 700, 700, 34819, 71),
                 # a script whose starting shell (800) is gone
                 801: ("bash", 1, 800, 0, 81), 802: ("python3", 801, 800, 0, 82),
                 # a queue (setsid nohup queue.sh &) of the same tool call as 512: a call of its own, and one of a step
                 # it runs in a session of the step's own
                 520: ("bash", 511, 520, 0, 54), 521: ("python3", 520, 520, 0, 55),
                 530: ("bash", 520, 530, 0, 56), 531: ("python3", 530, 530, 0, 57),
                 300: ("uc_log_printer", 1, 300, 0, 90)}
    MINE, OTHER_CLAUDE, PERSON, OTHER_TERMINAL, SCRIPT = 512, 611, 701, 500, 802
    QUEUE, STEP, NEXT_STEP = 521, 531, 541

    def __init__(self, test, window=False, probe=("--host", "192.0.2.7", "--backend", "probe")):
        directory = tempfile.TemporaryDirectory()
        test.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.build = self.root / "build"
        self.build.mkdir()
        (self.build / "CMakeCache.txt").write_text("")
        (self.build / "t.elf").write_text("")
        # no data: the build the fake printer's status names, 0
        (self.build / "t_flash.hex").write_text(":00000001FF\n")
        (self.build / "t.printer_args").write_text(
            "".join(f"{a}\n" for a in ("--device", "D", *probe)))
        self.log_dir = self.build / "rtt_log" / "t"
        self.log_dir.mkdir(parents=True)
        self.processes = dict(self.PROCESSES)
        self.rows = [printer_row(300, ["uc_log_printer", *probe, "--log_dir", str(self.log_dir),
                                       *([] if window else ["--disable_ui"])])]
        # probe_serial 0: no session with its probe yet
        # connection: never another one than its arguments name (changes 0; then nothing else of it counts)
        self.status = {"started_us": 1000, "log_seq": 10, "probe_serial": 0,
                       "connection": {"backend": "jlink", "by": "usb", "host": "", "probe": "", "changes": 0},
                       "firmware": {"state": "match", "build": 0}}
        self.answers = {}
        self.asked, self.killed = [], []
        self.now = 1_000_000.0
        self.as_ = self.MINE
        self.build_fails = False
        self.while_building = lambda: None
        # what sysfs shows: printer.debug_probes_on_usb, printer.probes_on_usb
        self.on_usb, self.jlinks = [], []

    def tool_call_ends(self):
        """The shell of MINE's tool call is gone, what it detached goes on: the queue, at its next step."""
        for pid in (511, 512, 530, 531):
            self.processes.pop(pid, None)
        self.processes[520] = ("bash", 1, 520, 0, 54)
        self.processes[540] = ("bash", 520, 540, 0, 58)
        self.processes[541] = ("python3", 540, 540, 0, 59)

    def build_target(self, _tree):
        self.while_building()
        if self.build_fails:
            commands.die("the build failed")

    def request(self, control, req, *_, **__):
        if not self.rows and control == uc_log_client.control_socket_path(self.log_dir):
            # as a unix connect says it
            raise FileNotFoundError(2, "No such file or directory")
        if req["cmd"] == "status":
            return self.status
        self.asked.append(req["cmd"])
        answer = self.answers.get(req["cmd"], {})
        if callable(answer):
            answer = answer()
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def process(self, pid):
        row = self.processes.get(pid)
        return owners.Process(pid, *row) if row else None

    def owned_by(self, pid):
        """The printer noted as started by the process `pid`."""
        with self.patched(as_=pid):
            owners.note_printer(self.log_dir, 300)

    @contextlib.contextmanager
    def patched(self, as_=None):
        with unittest.mock.patch.object(printer, "printers", lambda: list(self.rows)), \
                unittest.mock.patch.object(printer, "control_socket",
                                           lambda _t: self.build / "sock" if self.rows else None), \
                unittest.mock.patch.object(printer, "debug_probes_on_usb", lambda: list(self.on_usb)), \
                unittest.mock.patch.object(printer, "probes_on_usb", lambda: list(self.jlinks)), \
                unittest.mock.patch.object(printer, "firmware_line", return_value="target running"), \
                unittest.mock.patch.object(printer, "request", self.request), \
                unittest.mock.patch.object(session.Session, "ask",
                                           lambda _s, req, timeout=None: self.request(None, req)), \
                unittest.mock.patch.object(commands, "request", self.request), \
                unittest.mock.patch.object(commands, "build_target", self.build_target), \
                unittest.mock.patch.object(printer.Printer, "alive", lambda p: p.pid not in self.killed), \
                unittest.mock.patch.object(os, "kill", lambda pid, _signal: self.killed.append(pid)), \
                unittest.mock.patch.object(owners, "printer_owner", printer_owner), \
                unittest.mock.patch.object(owners, "process", self.process), \
                unittest.mock.patch.object(owners, "pids", lambda: list(self.processes)), \
                unittest.mock.patch.object(owners, "command_line", lambda pid: f"command of {pid}"), \
                unittest.mock.patch.object(owners, "CLAIMS", self.root / "claims"), \
                unittest.mock.patch.object(os, "getpid", return_value=as_ or self.as_), \
                unittest.mock.patch.object(time, "time", lambda: self.now):
            yield

    def run(self, *words, as_=None):
        """kvasir_bench COMMAND B T ARGS...: (exit code, what it said)."""
        name = 2 if words[0] == "printer" else 1
        args = kb.build_parser().parse_args(
            [*words[:name], str(self.build), "t", *words[name:]])
        out = io.StringIO()
        with self.patched(as_), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                session.run(args.command, args)
                code = 0
            except SystemExit as e:
                code = e.code
            except uc_log_client.ControlError as e:
                code = f"ControlError {e}"
        return code, out.getvalue()

    def main(self, *words, as_=None):
        """The same as a shell gives it: its words refused by the parser count too."""
        out = io.StringIO()
        argv = ["kvasir_bench.py", words[0], str(self.build), "t", *words[1:]]
        with self.patched(as_), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                unittest.mock.patch.object(sys, "argv", argv):
            try:
                kb.main()
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def since(self, as_=None, done=False):
        """(the log line number wait-for starts at, what was said about it)"""
        with self.patched(as_), contextlib.redirect_stderr(io.StringIO()) as err:
            tree = trees.Tree(str(self.build), "t")
            return printer.mark_seq(tree, self.build / "sock", done=done), err.getvalue()


class ProbeSaid(unittest.TestCase):
    """What changes the board says which probe it went to: a call that meant another board shows at once."""

    def test_flash_reset_and_cycle(self):
        for probe, said in ((("--host", "192.0.2.7", "--backend", "probe"), "the Kvasir probe at 192.0.2.7"),
                            (("--probe", "Some J-Link"), "probe 'Some J-Link'")):
            for words in (("flash", "--no-build"), ("reset",), ("reset", "--line"), ("cycle", "--no-build")):
                board = FakeBoard(self, probe=probe)
                code, out = board.run(*words)
                self.assertEqual(code, 0, out)
                self.assertIn(f"the log goes on ({said})", out, words)


class Mark(unittest.TestCase):
    """The place in the log wait-for and `log --since-mark` start at: the last flash or reset of this tool, or `mark`
    for a reset another tool or a hand made - and behind a flash or a reset that did not happen the moment it was
    asked for: a line of the boot before is no answer to it."""

    def test_the_command_sets_it_now(self):
        board = FakeBoard(self)
        self.assertEqual(board.run("reset")[0], 0)
        self.assertEqual(board.since(), (10, ""))
        board.status["log_seq"] = 25
        code, said = board.run("mark")
        self.assertEqual(code, 0, said)
        self.assertIn("mark set at line 25", said)
        self.assertEqual(board.since(), (25, ""))
        self.assertEqual(
            board.asked, ["reset"], "a mark does nothing to the board")

    def test_without_a_printer_there_is_nothing_to_mark(self):
        board = FakeBoard(self)
        board.rows = []
        code, said = board.run("mark")
        self.assertEqual(code, 1)
        self.assertIn("no printer runs for t", said)

    def test_a_refused_reset_leaves_no_old_line_to_wait_for(self):
        """The printer sits on the tree's probe and the call names another: the reset is refused, and a wait-for
        behind it found the line of the boot before - exit 0, a loop of ten resets that never happened."""
        board = FakeBoard(self)
        self.assertEqual(board.run("reset")[0], 0)
        board.status["log_seq"] = 40    # the boot's lines
        code, said = board.run("reset", "--debug-probe", "usb")
        self.assertEqual((code, board.asked), (4, ["reset"]), said)
        seq, said = board.since()
        self.assertEqual(seq, 40)
        self.assertIn(
            "the reset asked for last was refused, nothing was done", said)
        # the halt `crash` tells about is still the one of the boot that did happen
        self.assertEqual(board.since(done=True), (10, ""))
        # the next one that happens is the mark again
        board.status["log_seq"] = 41
        self.assertEqual(board.run("reset")[0], 0)
        self.assertEqual(board.since(), (41, ""))

    def test_a_flash_whose_build_fails_counts_as_one_that_did_not_happen(self):
        board = FakeBoard(self)
        self.assertEqual(board.run("flash", "--no-build")[0], 0)
        board.status["log_seq"] = 40
        board.build_fails = True
        for command in ("flash", "cycle"):
            self.assertEqual(board.run(command)[0], 1)
            seq, said = board.since()
            self.assertEqual(seq, 40, command)
            self.assertIn(f"the {command} asked for last failed", said)

    def test_what_came_after_a_reset_that_got_no_answer_is_still_seen(self):
        """The printer took the reset and did not answer in time: the board may have started again meanwhile."""
        board = FakeBoard(self)

        def answer():
            # the lines of the boot, before the printer gave up
            board.status["log_seq"] = 50
            return uc_log_client.ControlError("no target")
        board.answers["reset"] = answer
        code, _ = board.run("reset")
        self.assertEqual(code, 1)
        seq, said = board.since()
        self.assertEqual(seq, 10, "from the moment the reset was sent")
        self.assertIn("the reset asked for last failed", said)

    def test_two_sessions_refused_one_after_the_other_are_both_told(self):
        board = FakeBoard(self)
        self.assertEqual(board.run("reset")[0], 0)
        board.owned_by(board.OTHER_CLAUDE)
        for seq, who in ((40, board.MINE), (45, board.SCRIPT)):
            board.status["log_seq"] = seq
            self.assertEqual(board.run("reset", as_=who)[0], 4)
        for seq, who in ((40, board.MINE), (45, board.SCRIPT)):
            start, said = board.since(as_=who)
            self.assertEqual(start, seq)
            self.assertIn("the reset asked for last was refused", said)
        self.assertEqual(board.since(as_=board.OTHER_CLAUDE), (10, ""))
        # one that did reset clears its own note alone
        board.status["log_seq"] = 60
        self.assertEqual(board.run("reset", as_=board.OTHER_CLAUDE)[0], 0)
        self.assertEqual(board.since(as_=board.OTHER_CLAUDE), (60, ""))
        self.assertEqual(board.since()[0], 40)

    def test_what_is_noted_for_a_session_goes_with_it(self):
        board = FakeBoard(self)
        board.owned_by(board.OTHER_CLAUDE)
        self.assertEqual(board.run("reset", as_=board.SCRIPT)[0], 4)
        there = len(list(board.log_dir.iterdir()))
        del board.processes[801], board.processes[802]
        board.since()
        self.assertEqual(len(list(board.log_dir.iterdir())), there - 1)

    def test_a_flash_that_was_cut_off_leaves_no_old_line_to_wait_for(self):
        """`timeout` ends the command while it builds, and nothing of it runs any more: what tells the wait-for behind
        it must be there already."""
        board = FakeBoard(self)
        for command in ("flash", "cycle"):
            self.assertEqual(board.run("reset")[0], 0)
            mark = board.status["log_seq"]
            board.status["log_seq"] += 30
            seen = []
            board.while_building = lambda: seen.append(board.since())
            self.assertEqual(board.run(command)[0], 0)
            ((seq, said),) = seen
            self.assertEqual(seq, mark + 30, command)
            self.assertIn(f"the {command} asked for last has not ended", said)
            self.assertEqual(board.since(), (mark + 30, ""), "it did end")

    def test_a_mark_by_hand_is_behind_what_was_refused(self):
        board = FakeBoard(self)
        self.assertEqual(board.run("reset", "--debug-probe", "usb")[0], 4)
        board.status["log_seq"] = 50
        self.assertEqual(board.run("mark")[0], 0)
        self.assertEqual(board.since(), (50, ""))

    def test_a_session_of_the_same_number_is_another_one(self):
        """What was refused to a script that ended is not told to a later one that got its number."""
        board = FakeBoard(self)
        board.processes[800] = ("bash", 1, 800, 0, 80)
        self.assertEqual(board.run("reset")[0], 0)
        board.status["log_seq"] = 40
        self.assertEqual(board.run("reset", "--debug-probe",
                         "usb", as_=board.SCRIPT)[0], 4)
        self.assertEqual(board.since(as_=board.SCRIPT)[0], 40)
        board.processes[800] = ("bash", 1, 800, 0, 99)
        self.assertEqual(board.since(as_=board.SCRIPT), (10, ""))

    def test_a_cycle_refused_after_its_printer_started_is_told_too(self):
        """No printer ran when it was asked for, so there was no log to note a place in."""
        board = FakeBoard(self)
        rows, board.rows = board.rows, []

        def start(_tree):
            board.rows = rows
            board.owned_by(board.OTHER_CLAUDE)
            return 300
        with unittest.mock.patch.object(printer, "start_printer", start):
            code, said = board.run("cycle")
        self.assertEqual((code, board.asked), (4, []), said)
        self.assertIn("the cycle asked for last was refused", board.since()[1])

    def test_the_first_flash_of_a_tree_ends_too(self):
        """No printer ran there and no log directory was: the cycle makes both, and nothing of it is left undone."""
        board = FakeBoard(self)
        rows, board.rows = board.rows, []
        board.log_dir.rmdir()

        def start(tree):
            tree.log_dir.mkdir()
            board.rows = rows
            return 300
        with unittest.mock.patch.object(printer, "start_printer", start):
            code, said = board.run("cycle")
        self.assertEqual((code, board.asked), (0, ["flash"]), said)
        self.assertEqual(board.since(), (10, ""))

    def test_a_reset_whose_words_are_refused_leaves_no_old_line_to_wait_for(self):
        """Refused before the tree is known: a probe's name in no known form, two probes, an option nobody has."""
        for words in (("--debug-probe", "usb:XYZ"), ("--jlink", "A", "--debug-probe", "usb"), ("--jlink", "ip:"),
                      ("--takeover",)):
            board = FakeBoard(self)
            self.assertEqual(board.run("reset")[0], 0)
            board.status["log_seq"] = 40
            code, said = board.main("reset", *words)
            self.assertEqual((code, board.asked), (2 if words == (
                "--takeover",) else 1, ["reset"]), said)
            seq, said = board.since()
            self.assertEqual(seq, 40, words)
            self.assertIn("the reset asked for last", said)

    def test_what_an_earlier_printer_logged_says_nothing_about_this_one(self):
        """A refused reset, and the printer started again since: its lines are counted from 0."""
        board = FakeBoard(self)
        board.status["log_seq"] = 40
        self.assertEqual(board.run("reset", "--debug-probe", "usb")[0], 4)
        board.status.update(started_us=2000, log_seq=30)
        self.assertEqual(board.since(), (0, ""))

    def test_crash_behind_a_refused_reset_is_of_the_boot_that_did_happen(self):
        """The halt it tells about is of the last boot, so is the fault's line it looks for in the log."""
        board = FakeBoard(self)
        self.assertEqual(board.run("reset")[0], 0)
        board.status["log_seq"] = 40
        self.assertEqual(board.run("reset", "--debug-probe", "usb")[0], 4)
        board.answers["messages"] = {"messages": [
            {"time": "t", "level": "error", "text": "core halted: exception=3 pc=0x10000000", "kind": "halt"}]}
        asked = []

        def lines(_control, **filters):
            asked.append(filters["since_seq"])
            return [], {}
        with unittest.mock.patch.object(commands, "history", lines), \
                unittest.mock.patch.object(session.Session, "records",
                                           lambda *_: {"exception_names": [str(i) for i in range(16)]}), \
                unittest.mock.patch.object(image.Image, "is_code", lambda *_: False), \
                unittest.mock.patch.object(commands, "addr2line", return_value={}), \
                unittest.mock.patch.object(records, "full_records"), \
                unittest.mock.patch.object(records, "print_health_records"):
            code, said = board.run("crash")
        self.assertEqual((code, asked), (0, [10]), said)

    def test_another_session_s_refused_reset_does_not_move_the_owner_s_mark(self):
        board = FakeBoard(self)
        board.owned_by(board.MINE)
        self.assertEqual(board.run("reset")[0], 0)
        board.status["log_seq"] = 40
        self.assertEqual(
            board.run("reset", as_=board.OTHER_CLAUDE)[0], 4)
        self.assertEqual(board.since(), (10, ""), "the owner's own reset")
        self.assertEqual(board.since(as_=board.OTHER_CLAUDE)[0], 40)


class PrinterOwner(unittest.TestCase):
    """A headless printer belongs to the session that started it - the nearest `claude` above the call, else the shell
    session: another session's flash, cycle, reset, poke, panic, mark and stop are refused, exit 4, with whose it is and
    what to do. An owner that is gone blocks nobody."""

    ACTS = (("flash",), ("cycle",), ("reset",), ("poke", "0x20000000", "1"), ("panic",), ("mark",),
            ("printer", "stop"))

    def test_another_session_s_printer_is_refused(self):
        for words in self.ACTS:
            board = FakeBoard(self)
            board.owned_by(board.OTHER_CLAUDE)
            code, said = board.run(*words)
            self.assertEqual((code, board.asked, board.killed),
                             (4, [], []), (words, said))
            self.assertIn(
                "printer 300 belongs to another session: claude 610 (command of 610)", said)
            self.assertIn("--take-over", said)

    def test_the_session_s_own_printer_is_not(self):
        for words in self.ACTS[:-1]:
            board = FakeBoard(self)
            board.owned_by(board.MINE)
            board.answers.update(
                read={"unix_us": 1, "data": ["00000000"]}, write={"unix_us": 1, "data": ["01000000"]})
            code, said = board.run(*words)
            self.assertEqual(code, 0, (words, said))

    def test_stop_ends_the_own_one(self):
        board = FakeBoard(self)
        board.owned_by(board.MINE)
        self.assertEqual(board.run("printer", "stop")[0], 0)
        self.assertEqual(board.killed, [300])

    def test_a_command_that_only_looks_goes_through_it(self):
        board = FakeBoard(self)
        board.owned_by(board.OTHER_CLAUDE)
        board.answers["messages"] = {"messages": []}
        self.assertEqual(board.run("messages")[0], 0)

    def test_an_owner_that_is_gone_blocks_nobody_and_the_next_one_owns_it(self):
        for gone in ("ended", "its number given to another process"):
            board = FakeBoard(self)
            board.owned_by(board.OTHER_CLAUDE)
            del board.processes[611]    # the shell of its tool call
            if gone == "ended":
                del board.processes[610]
            else:
                board.processes[610] = ("vim", 1, 610, 0, 99)
            self.assertEqual(board.run("reset")[0], 0, gone)
            # now it is this session's
            self.assertEqual(board.run("reset", as_=board.SCRIPT)[0], 4, gone)

    def test_take_over(self):
        board = FakeBoard(self)
        board.owned_by(board.OTHER_CLAUDE)
        code, said = board.run("reset", "--take-over")
        self.assertEqual((code, board.asked), (0, ["reset"]), said)
        self.assertIn(
            "printer 300 taken over from claude 610 (command of 610)", said)
        self.assertEqual(board.run("reset")[0], 0)
        self.assertEqual(board.run("reset", as_=board.OTHER_CLAUDE)[0], 4)

    def test_a_person_s_terminals_are_one_owner(self):
        board = FakeBoard(self)
        board.owned_by(board.PERSON)
        self.assertEqual(
            board.run("reset", as_=board.OTHER_TERMINAL)[0], 0)
        code, said = board.run("reset")
        self.assertEqual(code, 4)
        self.assertIn("a shell at a terminal, session 700", said)

    def test_a_terminal_that_is_closed_leaves_its_printer(self):
        """What the terminals run in (a multiplexer's server) goes on, and is no part of any of them."""
        board = FakeBoard(self)
        board.processes[690] = ("zellij", 1, 690, 0, 69)
        board.processes[700] = ("fish", 690, 700, 34819, 70)
        board.owned_by(board.PERSON)
        self.assertEqual(board.run("reset")[0], 4)
        del board.processes[700], board.processes[701]
        self.assertEqual(board.run("reset")[0], 0)

    def test_a_terminal_a_claude_opened_is_no_person_s(self):
        """A program under a terminal of its own (`script`, an end-to-end test) in a claude's call."""
        board = FakeBoard(self)
        board.processes[514] = ("python3", 511, 514, 34820, 58)
        board.owned_by(514)
        self.assertEqual(board.run("reset")[0], 0)
        self.assertEqual(board.run("reset", as_=board.PERSON)[0], 4)

    def test_the_first_process_of_a_script_s_session_may_be_gone(self):
        board = FakeBoard(self)
        board.processes[800] = ("bash", 1, 800, 0, 80)
        board.owned_by(board.SCRIPT)
        del board.processes[800]
        self.assertEqual(board.run("reset", as_=board.SCRIPT)[0], 0)
        self.assertEqual(board.run("reset")[0], 4)

    def test_a_script_lives_as_long_as_one_process_of_its_session(self):
        board = FakeBoard(self)
        board.owned_by(board.SCRIPT)
        self.assertEqual(board.run("reset", as_=board.SCRIPT)[0], 0)
        code, said = board.run("reset")
        self.assertEqual(code, 4)
        self.assertIn("a script, session 800", said)
        del board.processes[801], board.processes[802]
        self.assertEqual(board.run("reset")[0], 0)

    def test_a_queue_keeps_its_printer_when_the_call_that_started_it_ends(self):
        """`setsid nohup queue.sh &` in a tool call: as long as that call's shell lives the claude stands above the
        queue, then nothing does. It is one owner all the same, whichever of its calls started the printer - in a step
        with a session of its own too -, and it is not the other claude."""
        for first in (FakeBoard.QUEUE, FakeBoard.STEP):
            for after in (FakeBoard.QUEUE, FakeBoard.NEXT_STEP):
                board = FakeBoard(self)
                board.owned_by(first)
                self.assertEqual(board.run("reset", as_=first)[0], 0)
                board.tool_call_ends()
                for words in (("reset",), ("flash",), ("printer", "stop")):
                    code, said = board.run(*words, as_=after)
                    self.assertEqual(code, 0, (first, after, words, said))
                self.assertEqual(
                    board.run("reset", as_=board.OTHER_CLAUDE)[0], 4)

    def test_a_queue_goes_on_with_the_printer_its_claude_started(self):
        """The printer is there before the queue: the queue's first call, one that only looks, joins the two."""
        for words in (("reset",), ("messages",)):
            board = FakeBoard(self)
            board.answers["messages"] = {"messages": []}
            board.owned_by(board.MINE)
            self.assertEqual(board.run(*words, as_=board.STEP)[0], 0)
            board.tool_call_ends()
            code, said = board.run("reset", as_=board.NEXT_STEP)
            self.assertEqual(code, 0, (words, said))
            # its claude ends: the queue still measures there
            del board.processes[510]
            code, said = board.run("reset", as_=board.OTHER_CLAUDE)
            self.assertEqual(code, 4)
            self.assertIn("a script, session 520 (command of 520)", said)
            # and with the queue the last of that owner is gone
            for pid in (520, 521, 540, 541):
                del board.processes[pid]
            code, said = board.run("reset", as_=board.OTHER_CLAUDE)
            self.assertEqual(code, 0, said)

    def test_notes_hold_what_still_runs(self):
        """Every tool call has a process session of its own, and every printer a note."""
        board = FakeBoard(self)
        board.owned_by(board.MINE)
        for pid in range(900, 905):
            board.processes[pid] = ("bash", 510, pid, 0, pid)
            self.assertEqual(board.run("reset", as_=pid)[0], 0)
            del board.processes[pid]
        (note,) = board.log_dir.glob("owner.*")
        self.assertEqual([r["pid"] for r in json.loads(
            note.read_text())["owner"]], [510, 511, 904])
        # the next printer
        board.processes[303] = board.processes.pop(300)
        with board.patched():
            owners.note_printer(board.log_dir, 303)
        self.assertEqual(
            [f.name for f in board.log_dir.glob("owner.*")], ["owner.303.json"])

    def test_the_terminal_a_claude_runs_in_is_not_its_own(self):
        """A call in the claude's own process session: the person's shell there outlives the claude."""
        board = FakeBoard(self)
        board.processes[510] = ("claude", 500, 500, 34817, 51)
        board.processes[513] = ("python3", 510, 500, 34817, 53)
        board.owned_by(513)
        self.assertEqual(board.run("reset", as_=board.PERSON)[0], 4)
        del board.processes[510], board.processes[513]
        self.assertEqual(board.run("reset", as_=board.OTHER_CLAUDE)[0], 0)

    def test_what_starts_scripts_for_the_whole_pc_is_no_owner(self):
        """Two scripts under one service of the PC (cron, ssh) or under the user's systemd are two owners, and the
        service, which always runs, keeps no printer for a script that ended."""
        for service in (("cron", 1, 900, 0, 5, os.getuid() + 1), ("systemd", 1, 900, 0, 5)):
            board = FakeBoard(self)
            board.processes[900] = service
            board.processes[801] = ("bash", 900, 800, 0, 81)
            board.processes[811] = ("bash", 900, 810, 0, 83)
            board.owned_by(board.SCRIPT)
            self.assertEqual(board.run("reset", as_=811)[0], 4, service)
            del board.processes[801], board.processes[802]
            self.assertEqual(board.run("reset", as_=811)[0], 0, service)

    def test_the_printer_itself_does_not_keep_its_owner_alive(self):
        """One a script started by hand runs in the script's session: when the script is gone it is nobody's."""
        board = FakeBoard(self)
        board.processes[300] = ("uc_log_printer", 1, 800, 0, 90)
        board.owned_by(board.SCRIPT)
        self.assertEqual(board.run("reset")[0], 4)
        del board.processes[801], board.processes[802]
        self.assertEqual(board.run("reset")[0], 0)

    def test_one_that_appears_during_the_build_is_seen(self):
        """The build takes its time: whose the board is is asked again before anything reaches it."""
        board = FakeBoard(self)
        board.while_building = lambda: board.owned_by(board.OTHER_CLAUDE)
        code, said = board.run("flash")
        self.assertEqual((code, board.asked), (4, []), said)

    def test_a_cycle_ends_no_printer_that_appeared_during_its_build(self):
        board = FakeBoard(self)
        other = board.build / "rtt_log" / "other"
        other.mkdir()
        rows, board.rows = [printer_row(300, ["uc_log_printer", "--host", "192.0.2.7", "--backend", "probe",
                                              "--log_dir", str(other), "--disable_ui"])], []

        def started():
            board.rows = rows
            with board.patched(as_=board.OTHER_CLAUDE):
                owners.note_printer(other, 300)
        board.while_building = started
        with unittest.mock.patch.object(printer, "control_socket", return_value=None):
            code, said = board.run("cycle")
        self.assertEqual((code, board.killed), (4, []), said)
        self.assertIn("printer 300 belongs to another session", said)

    def test_stop_asks_about_the_target_s_printer_alone(self):
        """Another session's printer of another target on the same probe is not the one that would end."""
        board = FakeBoard(self)
        board.owned_by(board.MINE)
        other = board.build / "rtt_log" / "other"
        board.processes[301] = ("uc_log_printer", 1, 301, 0, 91)
        with board.patched(as_=board.OTHER_CLAUDE):
            owners.note_printer(other, 301)
        board.rows.append(printer_row(301, ["uc_log_printer", "--host", "192.0.2.7", "--backend", "probe",
                                            "--log_dir", str(other), "--disable_ui"]))
        self.assertEqual(board.run("reset")[0], 4)
        self.assertEqual(board.run("printer", "stop")[0], 0)
        self.assertEqual(board.killed, [300])

    def test_every_way_past_a_refusal_is_one_the_command_line_takes(self):
        """A refusal that names --take-over names a command that has it."""
        words = {("printer", "start"): [], ("printer", "stop"): [], ("poke",): ["0x20000000", "1"],
                 ("peek",): ["0x20000000:4"], ("wait-for",): ["x"], ("claim",): ["--for", "1h"]}
        for command in session.REGISTRY:
            if not command.target:
                continue
            for claimed in (False, True):
                board = FakeBoard(self)
                exe = board.build / printer.PRINTER
                exe.parent.mkdir(parents=True)
                exe.touch()
                if claimed:
                    board.rows = []
                    self.assertEqual(
                        board.run("claim", "--for", "2h", as_=board.OTHER_CLAUDE)[0], 0)
                else:
                    board.owned_by(board.OTHER_CLAUDE)
                    if command.path not in ((c[0],) if len(c) == 1 else c for c in self.ACTS):
                        continue
                given = words.get(command.path, [])
                with unittest.mock.patch.object(subprocess, "run",
                                                return_value=subprocess.CompletedProcess([], 0, "", "")):
                    code, said = board.run(*command.path, *given)
                if code != 4:
                    continue
                self.assertIn("--take-over", said, command.path)
                way = re.search(
                    r"kvasir_bench\.py ((?:printer )?\S+) \S+ t --take-over", said)
                again = way.group(1).split() if way else command.path
                if way is None:
                    self.assertIn("the same command with --take-over", said)
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    try:
                        kb.build_parser().parse_args([*again, str(board.build), "t", *words.get(tuple(again), []),
                                                      "--take-over"])
                    except SystemExit:
                        self.fail(f"{command.path}: {said}\n{err.getvalue()}")

    def test_a_printer_nobody_noted(self):
        """Started by hand: whose it is only its parents can tell - a session that still runs it."""
        board = FakeBoard(self)
        self.assertEqual(board.run("reset")[0], 0)
        board.processes[300] = ("uc_log_printer", 611, 611, 0, 90)
        self.assertEqual(board.run("reset")[0], 4)
        self.assertEqual(board.run("reset", as_=board.OTHER_CLAUDE)[0], 0)

    def test_a_note_of_an_earlier_printer_counts_for_none(self):
        board = FakeBoard(self)
        board.owned_by(board.OTHER_CLAUDE)
        board.processes[300] = ("uc_log_printer", 1, 300, 0, 95)
        self.assertEqual(board.run("reset")[0], 0)

    def test_a_printer_with_a_window_is_used_as_before(self):
        board = FakeBoard(self, window=True)
        board.owned_by(board.PERSON)
        self.assertEqual(board.run("reset")[0], 0)
        code, said = board.run("printer", "stop")
        self.assertEqual((code, board.killed), (4, []))
        self.assertIn("has a window", said)

    def test_another_target_s_printer_on_the_same_probe_counts_too(self):
        """A Kvasir probe on the network takes several clients: a flash for another target would replace the image
        under that session's run."""
        board = FakeBoard(self)
        board.owned_by(board.OTHER_CLAUDE)
        other = board.build / "rtt_log" / "other"
        board.log_dir.rename(other)
        board.log_dir.mkdir()
        board.rows = [printer_row(300, ["uc_log_printer", "--host", "192.0.2.7", "--backend", "probe", "--log_dir",
                                        str(other), "--disable_ui"])]
        for words in (("flash",), ("cycle",)):
            code, said = board.run(*words)
            self.assertEqual((code, board.asked, board.killed),
                             (4, [], []), said)
            self.assertIn("printer 300 belongs to another session", said)

    def test_a_started_printer_is_noted(self):
        board = FakeBoard(self)

        class Proc:
            pid = 300

            def __init__(self, *_, **__):
                pass

            def poll(self):
                return None
        exe = board.build / printer.PRINTER
        exe.parent.mkdir(parents=True)
        exe.touch()
        rows, board.rows = board.rows, []
        with board.patched(), unittest.mock.patch.object(subprocess, "Popen", Proc), \
                unittest.mock.patch.object(subprocess, "run",
                                           return_value=subprocess.CompletedProcess([], 0, "", "")), \
                unittest.mock.patch.object(time, "sleep"):
            printer.start_printer(trees.Tree(str(board.build), "t"))
        board.rows = rows
        self.assertEqual(board.run("reset", as_=board.OTHER_CLAUDE)[0], 4)

    def test_a_printer_is_its_session_s_from_its_first_moment(self):
        board = FakeBoard(self)
        rows, seen = board.rows, []

        def starting(_seconds):
            board.rows = rows
            seen.append(board.run("reset", as_=board.OTHER_CLAUDE)[0])
            board.rows = []
        self.assertEqual(self.start_beside(
            board, ended=False, sleep=starting)[0], 0)
        self.assertEqual(seen, [4])
        self.assertEqual(
            (board.log_dir / "printer.out").read_text(), "starting\n")

    def start_beside(self, board, ended, sleep=lambda _seconds: None):
        """printer start with nothing in its way yet: (exit code, what it said). ended: the printer it starts finds
        another one on the log directory and ends at once."""
        exe = board.build / printer.PRINTER
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.touch()

        class Proc:
            pid = 302 if ended else 300

            def __init__(self, _cmd, stdout, **_):
                stdout.write(
                    "another printer already serves this\n" if ended else "starting\n")

            def poll(self):
                return 1 if ended else None
        board.processes[302] = ("uc_log_printer", 512, 302, 0, 92)
        board.rows = []
        with unittest.mock.patch.object(subprocess, "Popen", Proc), \
                unittest.mock.patch.object(subprocess, "run",
                                           return_value=subprocess.CompletedProcess([], 0, "", "")), \
                unittest.mock.patch.object(time, "sleep", sleep):
            return board.run("printer", "start")

    def test_of_two_printers_started_at_one_moment_the_one_that_lives_keeps_its_owner(self):
        """Both sessions found nobody there. The printer's lock ends one of the two, and that one's session must leave
        nothing where the other's note and output are."""
        board = FakeBoard(self)
        rows = board.rows
        board.owned_by(board.OTHER_CLAUDE)
        (board.log_dir / "printer.out").write_text("the first one's")
        files = sorted(board.log_dir.iterdir())
        code, said = self.start_beside(board, ended=True)
        self.assertEqual(code, 1, said)
        self.assertIn("another printer already serves this", said)
        self.assertEqual(
            (board.log_dir / "printer.out").read_text(), "the first one's")
        self.assertEqual(sorted(board.log_dir.iterdir()), files)
        board.rows = rows
        for who, expected in ((board.MINE, 4), (board.SCRIPT, 4), (board.OTHER_CLAUDE, 0)):
            code, said = board.run("reset", as_=who)
            self.assertEqual(code, expected, said)

    def test_status_says_whose_it_is(self):
        board = FakeBoard(self)
        for owner, text in ((board.MINE, "yours"), (board.OTHER_CLAUDE, "claude 610 (command of 610)")):
            board.owned_by(owner)
            with board.patched(), contextlib.redirect_stdout(io.StringIO()) as out:
                printer.print_printer(board.rows[0])
            self.assertIn(f"started by: {text}", out.getvalue())
        del board.processes[610], board.processes[611]
        with board.patched(), contextlib.redirect_stdout(io.StringIO()) as out:
            printer.print_printer(board.rows[0])
        self.assertIn(
            "started by: claude 610 (command of 610), gone: nobody's now", out.getvalue())

    def test_the_owner_from_proc(self):
        """The real /proc of this test: a child in a session of its own is this test's owner, and known by its own
        session too."""
        mine = owners.owner_of(os.getpid())
        self.assertIsNotNone(mine)
        self.assertTrue(owners.alive(mine))
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE, start_new_session=True)
        try:
            theirs = owners.owner_of(child.pid)
            self.assertTrue(owners.same(theirs, mine))
            self.assertIn(("script", child.pid), [
                          (r.kind, r.pid) for r in theirs.roots])
            self.assertTrue(owners.alive(theirs))
        finally:
            child.communicate(b"\n")
        self.assertIsNone(owners.process(child.pid))


class Claim(unittest.TestCase):
    """A probe claimed for a time with no printer on it (between two runs of a series): another session's flash,
    reset, printer start ... are refused until the claim's end, its release, or its owner's end."""

    def test_a_claimed_probe_is_refused_until_the_end(self):
        board = FakeBoard(self)
        code, said = board.run(
            "claim", "--for", "2h", "--note", "a series of runs", as_=board.OTHER_CLAUDE)
        self.assertEqual(code, 0, said)
        for words in (("flash",), ("reset",), ("cycle",), ("printer", "stop")):
            code, said = board.run(*words)
            self.assertEqual((code, board.asked, board.killed),
                             (4, [], []), said)
            self.assertIn(
                "the Kvasir probe at 192.0.2.7 is claimed by claude 610 (command of 610)", said)
            self.assertIn("a series of runs", said)
        self.assertEqual(
            board.run("reset", as_=board.OTHER_CLAUDE)[0], 0, "its own claim")
        board.now += 2 * 3600 - 1
        self.assertEqual(board.run("reset")[0], 4)
        board.now += 2
        self.assertEqual(board.run("reset")[0], 0)

    def test_no_printer_is_started_on_it(self):
        board = FakeBoard(self)
        board.rows = []
        exe = board.build / printer.PRINTER
        exe.parent.mkdir(parents=True)
        exe.touch()
        self.assertEqual(
            board.run("claim", "--for", "30m", as_=board.OTHER_CLAUDE)[0], 0)
        with unittest.mock.patch.object(subprocess, "Popen") as popen, \
                unittest.mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
            for words in (("printer", "start"), ("peek", "0x20000000:4"), ("flash",)):
                code, said = board.run(*words)
                self.assertEqual(code, 4, (words, said))
                self.assertIn("is claimed by", said)
            popen.assert_not_called()

    def test_a_dead_owner_s_claim_and_a_released_one_block_nobody(self):
        board = FakeBoard(self)
        self.assertEqual(
            board.run("claim", "--for", "2h", as_=board.OTHER_CLAUDE)[0], 0)
        self.assertEqual(board.run("release")[0], 4, "somebody else's")
        self.assertEqual(
            board.run("release", as_=board.OTHER_CLAUDE)[0], 0)
        self.assertEqual(board.run("reset")[0], 0)
        self.assertEqual(
            board.run("claim", "--for", "2h", as_=board.OTHER_CLAUDE)[0], 0)
        del board.processes[610], board.processes[611]
        self.assertEqual(board.run("reset")[0], 0)

    def test_take_over_ends_it(self):
        board = FakeBoard(self)
        self.assertEqual(
            board.run("claim", "--for", "2h", as_=board.OTHER_CLAUDE)[0], 0)
        self.assertEqual(board.run("claim", "--for", "1h")[0], 4)
        self.assertEqual(board.run("reset", "--take-over")[0], 0)
        self.assertEqual(board.run("reset")[0], 0)
        self.assertEqual(
            board.run("claim", "--for", "2h", as_=board.OTHER_CLAUDE)[0], 0)
        code, said = board.run("release", "--take-over")
        self.assertEqual(code, 0, said)
        self.assertIn("ended the claim of claude 610", said)
        self.assertEqual(board.run("reset")[0], 0)

    def test_printer_start_takes_it_over(self):
        board = FakeBoard(self)
        self.assertEqual(board.run("claim", "--for", "2h",
                         as_=board.OTHER_CLAUDE)[0], 0)
        # (the printer's own start is another test's)
        with unittest.mock.patch.object(printer, "start_printer", return_value=300):
            self.assertEqual(board.run("printer", "start")[0], 4)
            code, said = board.run("printer", "start", "--take-over")
            self.assertEqual(code, 0, said)
            self.assertIn("ended the claim of claude 610", said)
            self.assertEqual(board.run("printer", "start")[0], 0)

    def test_a_queue_keeps_the_claim_of_its_claude(self):
        for first in (FakeBoard.MINE, FakeBoard.STEP):
            board = FakeBoard(self)
            self.assertEqual(
                board.run("claim", "--for", "2h", as_=first)[0], 0)
            self.assertEqual(board.run("reset", as_=board.QUEUE)[0], 0)
            board.tool_call_ends()
            self.assertEqual(board.run("reset", as_=board.NEXT_STEP)[0], 0)
            # a second claim of one owner replaces the first, whatever it is known by now
            self.assertEqual(board.run("claim", "--for",
                             "1h", as_=board.NEXT_STEP)[0], 0)
            self.assertEqual(len(list((board.root / "claims").iterdir())), 1)
            self.assertEqual(board.run("reset", as_=board.OTHER_CLAUDE)[0], 4)

    ANY_USB, USB = ("--backend", "probe", "--usb_probe", "any"), (("0BADF00D", "Kvasir probe", "1-2"),
                                                                  ("0BADF11D", "Kvasir probe", "1-3"))

    def test_a_name_that_does_not_say_which_probe_is_not_claimed(self):
        """Two of the kind on USB, or whichever a search finds: no other session's name could be told to be that one."""
        jlinks = [("12345678", "J-Link", ""), ("87654321", "J-Link", "Some")]
        for probe, words in ((self.ANY_USB, ()), (("--backend", "probe"), ()), (("--probe", ""), ()),
                             (("--host", "192.0.2.7", "--backend", "probe"), ("--debug-probe", "net"))):
            board = FakeBoard(self, probe=probe)
            board.rows, board.on_usb, board.jlinks = [], self.USB, jlinks
            code, said = board.run("claim", "--for", "2h", *words)
            self.assertEqual(code, 1, (probe, said))
            self.assertIn("does not say which probe", said)
            self.assertFalse((board.root / "claims").exists())

    def test_the_one_probe_there_is_is_claimed_by_its_serial_number(self):
        """And stays claimed when a second one is plugged in."""
        for probe, on_usb, jlinks, use in (
                (self.ANY_USB, self.USB[:1], [],
                 ("--debug-probe", "usb:0BADF00D")),
                (("--probe", ""), [], [("12345678", "J-Link", "Some")], ("--jlink", "Some"))):
            board = FakeBoard(self, probe=probe)
            board.rows, board.on_usb, board.jlinks = [], on_usb, jlinks
            code, said = board.run(
                "claim", "--for", "2h", as_=board.OTHER_CLAUDE)
            self.assertEqual(code, 0, said)
            board.on_usb = [*on_usb, ("0BADF22D", "Kvasir probe", "1-4")]
            board.jlinks = [*jlinks, ("87654321", "J-Link", "Other")]
            code, said = board.run("reset", *use)
            self.assertEqual(code, 4, said)
            self.assertIn("is claimed by claude 610", said)

    def test_the_one_probe_on_usb_is_not_a_claimed_one_that_was_unplugged(self):
        board = FakeBoard(self, probe=self.ANY_USB)
        board.rows, board.on_usb = [], self.USB[:1]
        self.assertEqual(board.run("claim", "--for", "2h",
                         as_=board.OTHER_CLAUDE)[0], 0)
        with unittest.mock.patch.object(printer, "need_printer", return_value=board.build / "sock"):
            self.assertEqual(board.run("reset")[0], 4)
            board.on_usb = self.USB[1:]
            self.assertEqual(board.run("reset")[0], 0)

    def test_a_claim_under_another_name_of_maybe_the_same_probe_is_said(self):
        """A Kvasir probe is on USB and on the network at once, and only its serial number says that two names are one
        probe: by that it is refused, else told."""
        usb, address = ("--debug-probe",
                        "usb:0BADF00D"), ("--debug-probe", "host:192.0.2.7")
        serial, port = (
            "--debug-probe", "net:0badf00d"), ("--debug-probe", "host:192.0.2.7:4000")
        for claimed, used, code in ((usb, address, 0), (address, usb, 0), (address, port, 0), (usb, serial, 4),
                                    (serial, usb, 4), (usb, ("--debug-probe", "usb"), 0)):
            board = FakeBoard(self)
            board.rows, board.on_usb = [], self.USB
            self.assertEqual(board.run("claim", "--for", "2h",
                             *claimed, as_=board.OTHER_CLAUDE)[0], 0)
            with unittest.mock.patch.object(printer, "need_printer", return_value=board.build / "sock"):
                got, said = board.run("reset", *used)
            self.assertEqual(got, code, (claimed, used, said))
            self.assertIn("claimed by claude 610", said)
            if code == 0:
                self.assertEqual(said.count("may be the same probe"), 1, said)
        # another session's printer there: the same
        board = FakeBoard(self)
        board.owned_by(board.OTHER_CLAUDE)
        other = board.build / "rtt_log" / "other"
        board.log_dir.rename(other)
        board.log_dir.mkdir()
        board.rows = [printer_row(300, ["uc_log_printer", "--host", "192.0.2.7", "--backend", "probe", "--log_dir",
                                        str(other), "--disable_ui"])]
        with unittest.mock.patch.object(printer, "need_printer", return_value=board.build / "sock"):
            for used, code in ((usb, 0), (("--debug-probe", "host:192.0.2.8"), 0), (address, 4)):
                got, said = board.run("reset", *used)
                self.assertEqual(got, code, said)
                self.assertEqual(said.count(
                    "may be on the same probe"), 1 if used == usb else 0, said)

    def test_a_printer_on_the_probe_tells_its_serial_number(self):
        """USB and the network, or two names there: the names do not tell, the serial number a printer that sits on the
        probe answers does - the same probe is refused, another one not worth a word."""
        usb, other_usb = (
            "--debug-probe", "usb:0BADF00D"), ("--debug-probe", "usb:0BADF11D")
        address = ("--debug-probe", "host:192.0.2.7")
        # claimed under one name, used under another; the tree's own printer sits at 192.0.2.7
        for claimed, used, serial, code in ((usb, address, 0x0BADF00D, 4), (address, usb, 0x0BADF00D, 4),
                                            (other_usb, address, 0x0BADF00D,
                                             0), (address, other_usb, 0x0BADF00D, 0),
                                            (("--debug-probe", "net:0badf00d"),
                                             address, 0x0BADF00D, 4),
                                            (("--debug-probe", "net:0badf11d"), address, 0x0BADF00D, 0)):
            board = FakeBoard(self)
            board.on_usb = self.USB
            board.status["probe_serial"] = serial
            self.assertEqual(board.run("claim", "--for", "2h",
                             *claimed, as_=board.OTHER_CLAUDE)[0], 0)
            with unittest.mock.patch.object(printer, "need_printer", return_value=board.build / "sock"):
                got, said = board.run("reset", *used)
            self.assertEqual(got, code, (claimed, used, said))
            self.assertNotIn("may be the same probe", said)

    def test_another_session_s_printer_tells_its_probe_s_serial_number(self):
        for serial, words, code, maybe in (
                (0x0BADF00D, "usb:0BADF00D", 4,
                 0), (0x0BADF00D, "usb:0BADF11D", 0, 0),
                (0x0BADF00D, "net:0badf00d", 4, 0),
                # no session yet, so nothing told: as the names say
                (0, "usb:0BADF00D", 0, 1), (0, "net:0badf00d", 0, 1)):
            board = FakeBoard(self)
            board.owned_by(board.OTHER_CLAUDE)
            other = board.build / "rtt_log" / "other"
            board.log_dir.rename(other)
            board.log_dir.mkdir()
            board.rows = [printer_row(300, ["uc_log_printer", "--host", "192.0.2.7", "--backend", "probe",
                                            "--log_dir", str(other), "--disable_ui"])]
            board.on_usb = self.USB
            board.status["probe_serial"] = serial
            with unittest.mock.patch.object(printer, "need_printer", return_value=board.build / "sock"):
                got, said = board.run("reset", "--debug-probe", words)
            self.assertEqual(got, code, (words, said))
            self.assertEqual(said.count(
                "may be on the same probe"), maybe, said)

    def test_a_window_tells_whose_address_it_is(self):
        """As a printer without one - and where a person connected it to another probe, it is that probe's printer: what
        it was started with, the address used here, is nobody's then."""
        on_usb = {"backend": "probe", "by": "usb",
                  "host": "", "probe": "0BADF11D", "changes": 1}
        for window, now, claimed, code, maybe in (
                (False, None, "usb:0BADF00D", 0,
                 0), (False, None, "usb:0BADF11D", 4, 0),
                (True, None, "usb:0BADF00D", 0,
                 0), (True, None, "usb:0BADF11D", 4, 0),
                (True, on_usb, "usb:0BADF11D", 0, 1), (True, on_usb, "usb:0BADF00D", 0, 1)):
            board = FakeBoard(self)
            other = board.build / "rtt_log" / "other"
            board.log_dir.rename(other)
            board.log_dir.mkdir()
            board.rows = [printer_row(300, ["uc_log_printer", "--host", "192.0.2.7", "--backend", "probe",
                                            "--log_dir", str(other), *([] if window else ["--disable_ui"])])]
            board.on_usb = self.USB
            board.status["probe_serial"] = 0x0BADF11D
            if now:
                board.status["connection"] = now
            self.assertEqual(board.run(
                "claim", "--for", "2h", "--debug-probe", claimed, as_=board.OTHER_CLAUDE)[0], 0)
            with unittest.mock.patch.object(printer, "need_printer", return_value=board.build / "sock"):
                got, said = board.run(
                    "reset", "--debug-probe", "host:192.0.2.7")
            self.assertEqual(got, code, (window, now, claimed, said))
            self.assertEqual(said.count("may be the same probe"),
                             maybe, (window, now, claimed, said))

    def test_a_printer_on_whichever_probe_tells_which(self):
        """Two of them on USB: "any" does not say which, and no other printer's answer may stand for it."""
        for serial, code in ((0x0BADF00D, 4), (0x0BADF11D, 0)):
            board = FakeBoard(self)
            board.owned_by(board.OTHER_CLAUDE)
            other = board.build / "rtt_log" / "other"
            board.log_dir.rename(other)
            board.log_dir.mkdir()
            board.rows = [printer_row(300, ["uc_log_printer", "--backend", "probe", "--usb_probe", "any",
                                            "--log_dir", str(other), "--disable_ui"])]
            board.on_usb = self.USB
            board.status["probe_serial"] = serial
            with unittest.mock.patch.object(printer, "need_printer", return_value=board.build / "sock"):
                got, said = board.run("reset", "--debug-probe", "usb:0BADF00D")
            self.assertEqual(got, code, (serial, said))
            self.assertNotIn("may be on the same probe", said)

    def test_a_printer_that_hangs_is_asked_once(self):
        """Its answer is waited for: with every claim and every look anew a command would stand for a minute."""
        board = FakeBoard(self)
        board.rows = []
        for n in range(4):
            log_dir = board.build / "rtt_log" / f"other{n}"
            log_dir.mkdir()
            board.rows.append(printer_row(300 + n, ["uc_log_printer", "--host", "192.0.2.7", "--backend", "probe",
                                                    "--log_dir", str(log_dir), "--disable_ui"]))
        board.on_usb = self.USB
        for claimed in ("usb:0BADF00D", "usb:0BADF11D"):
            self.assertEqual(board.run(
                "claim", "--for", "2h", "--debug-probe", claimed, as_=board.OTHER_CLAUDE)[0], 0)
        theirs = [uc_log_client.control_socket_path(
            p.log_dir) for p in board.rows]
        asked, answers = [], board.request

        def hangs(control, req, *args, **kwargs):
            if control not in theirs:
                return answers(control, req, *args, **kwargs)
            asked.append(control)
            raise TimeoutError("timed out")
        board.request = hangs
        with unittest.mock.patch.object(printer, "need_printer", return_value=board.build / "sock"):
            got, said = board.run("reset", "--debug-probe", "host:192.0.2.7")
        self.assertEqual(got, 0, said)
        self.assertEqual(sorted(asked), sorted(theirs))

    def test_a_claim_says_who_is_only_told_of_it(self):
        board = FakeBoard(self)
        said = board.run("claim", "--for", "2h",
                         "--debug-probe", "usb:0BADF00D")[1]
        self.assertIn("is refused where its serial number is known - from the name, or from a printer that "
                      "sits on the probe - and else only told of this claim", " ".join(said.split()))

    def test_a_printer_that_does_not_answer_tells_nothing(self):
        def told(*words):
            tree = unittest.mock.Mock(serials={})
            return printer.told_serial(tree, printer_row(300, ["uc_log_printer", "--log_dir", "/nowhere", *words]))
        on_probe = ("--host", "192.0.2.7", "--backend",
                    "probe", "--disable_ui")
        for answer in (FileNotFoundError(2, "gone"), uc_log_client.ControlError("no JSON line"), [{"cmd": "status"}]):
            with unittest.mock.patch.object(printer, "request", side_effect=answer):
                self.assertEqual(told(*on_probe), "")
        with unittest.mock.patch.object(printer, "request", return_value={"probe_serial": 0x0BADF00D}):
            self.assertEqual(told(*on_probe), "0BADF00D")
        # a J-Link's number is no Kvasir probe's, and nobody asks for it
        with unittest.mock.patch.object(printer, "request", side_effect=AssertionError):
            self.assertEqual(told("--disable_ui"), "")

    def test_another_probe_is_not_claimed(self):
        board = FakeBoard(self)
        self.assertEqual(board.run("claim", "--for", "2h", "--debug-probe",
                         "host:192.0.2.8", as_=board.OTHER_CLAUDE)[0], 0)
        self.assertEqual(board.run("reset")[0], 0)

    def test_a_probe_with_somebody_s_printer_is_not_to_be_claimed(self):
        board = FakeBoard(self)
        board.owned_by(board.OTHER_CLAUDE)
        self.assertEqual(board.run("claim", "--for", "2h")[0], 4)

    def test_every_claim_has_an_end(self):
        board = FakeBoard(self)
        for text in ("0m", "25h", "2", "-1h", "forever", "1441m"):
            code, said = board.run("claim", f"--for={text}")
            self.assertEqual(code, 1, text)
            self.assertIn("--for takes 30s, 45m or 2h, at most 24h", said)

    def test_a_broken_claim_file_blocks_nobody(self):
        board = FakeBoard(self)
        (board.root / "claims").mkdir()
        (board.root / "claims" / "x.json").write_text("{")
        self.assertEqual(board.run("reset")[0], 0)

    def test_status_lists_the_claims(self):
        board = FakeBoard(self)
        self.assertEqual(board.run("claim", "--for", "2h",
                         "--note", "a series", as_=board.OTHER_CLAUDE)[0], 0)
        with board.patched(), contextlib.redirect_stdout(io.StringIO()) as out:
            commands.status(None, types.SimpleNamespace(
                build=None, target=None))
        self.assertIn(
            "claimed: the Kvasir probe at 192.0.2.7 by claude 610 (command of 610) until", out.getvalue())
        self.assertIn("a series", out.getvalue())


class ServingPrinterProbe(unittest.TestCase):
    """Every command goes through the printer that serves the target - found by its log directory, whatever probe it
    was started on. On another probe than the tree's (the tree was pointed elsewhere since, a person connected the
    printer to another one in its window, or the call names one): a command that changes the board is refused, one that only looks says whose answers these are."""

    def need(self, tree_args, printer_args, acts, debug_probe=None, jlink=None, now=None):
        """now: the connection the printer answers, as (backend, by, host, probe, serial number) - it was changed over
        once then; None: never; an exception: it does not answer."""
        def answered(control, req, *_, **__):
            if isinstance(now, Exception):
                raise now
            if "other" in str(control):
                raise FileNotFoundError(2, "no printer")
            self.assertEqual(req, {"cmd": "status"})
            *place, serial = now or ("jlink", "usb", "", "", 0)
            return {"cmd": "status", "probe_serial": serial,
                    "connection": {**dict(zip(("backend", "by", "host", "probe"), place)), "changes": int(bool(now))}}
        with tempfile.TemporaryDirectory() as b:
            Path(b, "CMakeCache.txt").write_text("")
            Path(b, "t.elf").write_text("")
            Path(b, "t.printer_args").write_text(
                "".join(f"{a}\n" for a in ("--device", "D", *tree_args)))
            tree = trees.Tree(b, "t", debug_probe, jlink=jlink)
            self.tree = tree
            rows = [printer_row(300, ["uc_log_printer", *printer_args, "--log_dir", str(tree.log_dir)]),
                    printer_row(301, ["uc_log_printer", "--probe", "Elsewhere", "--log_dir", "/other"])]
            with unittest.mock.patch.object(printer, "printers", return_value=rows), \
                    unittest.mock.patch.object(printer, "probes_on_usb", return_value=self.JLINKS), \
                    unittest.mock.patch.object(printer, "debug_probes_on_usb", return_value=[]), \
                    unittest.mock.patch.object(printer, "debug_probes_on_net", return_value=self.NETWORK), \
                    unittest.mock.patch.object(printer, "control_socket", return_value=Path(b, "sock")), \
                    unittest.mock.patch.object(printer, "request", answered), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                try:
                    return printer.need_printer(tree, "x", acts) == Path(b, "sock"), err.getvalue()
                except SystemExit as e:
                    return e.code, err.getvalue()

    USB = ("--backend", "probe", "--usb_probe", "any")
    NET = ("--host", "192.0.2.7", "--backend", "probe")
    JLINKS = [("123", "J-Link", "Some J-Link")]
    NETWORK = [{"on": "net", "serial": "0badf00d", "name": "bench", "address": "192.0.2.7", "control_port": 7332},
               {"on": "net", "serial": "0badf11d", "name": "other", "address": "192.0.2.8", "control_port": 7332}]

    def test_on_the_tree_s_probe_nothing_is_said(self):
        for args in (self.USB, self.NET, ("--probe", "Some J-Link"), ()):
            for acts in (False, True):
                self.assertEqual(self.need(args, args, acts), (True, ""), args)

    def test_a_command_that_changes_the_board_is_refused(self):
        code, said = self.need(self.NET, self.USB, acts=True)
        self.assertEqual(code, 4)
        self.assertIn("printer 300 serves t on the Kvasir probe on USB, and t is on the Kvasir probe at 192.0.2.7 now: "
                      "through it this would change the board on ITS probe", said)
        self.assertNotIn("301", said)

    def test_a_command_that_looks_says_whose_answers_these_are(self):
        used, said = self.need(self.NET, self.USB, acts=False)
        self.assertTrue(used)
        self.assertIn("printer 300 serves t on the Kvasir probe on USB, and t is on the Kvasir probe at 192.0.2.7 now: "
                      "what follows comes from that printer", said)

    def test_one_call_s_probe_counts_too(self):
        """--debug-probe and --jlink name this call's probe: a printer of the target on the tree's own is then
        the one on another probe."""
        self.assertEqual(self.need(("--probe", "Some J-Link"), ("--probe", "Some J-Link"), True, debug_probe="usb")[0],
                         4)
        self.assertEqual(self.need(("--probe", "Some J-Link"), ("--probe", "Some J-Link"), True,
                                   jlink="Another")[0], 4)
        self.assertEqual(self.need(
            self.USB, ("--probe", "Some J-Link"), True, jlink="Some J-Link"), (True, ""))

    def test_a_printer_connected_elsewhere_in_its_window(self):
        """Its arguments stay what they were: the answer counts, both ways - and with no window nobody asks."""
        jlink, net = ("--probe", "Some J-Link"), ("probe",
                                                  "address", "192.0.2.7", "", 0)
        code, said = self.need(jlink, jlink, True, now=net)
        self.assertEqual(code, 4)
        self.assertIn("printer 300 serves t on the Kvasir probe at 192.0.2.7, and t is on probe 'Some J-Link' now",
                      said)
        self.assertEqual(self.need(self.NET, jlink, True, now=net), (True, ""))
        self.assertEqual(self.need(self.USB, jlink, True, now=(
            "probe", "usb", "", "", 0)), (True, ""))
        self.assertEqual(self.need(jlink, self.USB, True, now=(
            "jlink", "usb", "", "Some J-Link", 0)), (True, ""))
        # the nickname and the serial number a row of the window's list picks it by
        self.assertEqual(self.need(jlink, self.USB, True, now=(
            "jlink", "usb", "", "123", 0)), (True, ""))
        self.assertEqual(
            self.need(jlink, (*jlink, "--disable_ui"), True, now=net), (True, ""))

    def test_connected_elsewhere_the_names_have_to_tell(self):
        """What passes for a printer that is where it was started - an address and a name, whichever J-Link there is -
        is no yes for one somebody connected to another probe: its serial number says it, or the command is refused."""
        for tree_args, now, code in (
                (self.NET, ("probe", "search", "", "0BADF11D", 0x0BADF11D), 4),
                (self.NET, ("probe", "search", "", "0BADF00D", 0x0BADF00D), True),
                # the same, no session there yet
                (self.NET, ("probe", "search", "", "0BADF00D", 0), 4),
                (("--backend", "probe", "--probe", "bench"),
                 ("probe", "search", "", "0BADF00D", 0x0BADF00D), True),
                (("--backend", "probe", "--probe", "0badf00d"),
                 ("probe", "search", "", "0BADF11D", 0x0BADF11D), 4),
                # on USB and on the network: two ways, as everywhere
                (("--backend", "probe", "--usb_probe", "0BADF00D"),
                 ("probe", "search", "", "0BADF00D", 0x0BADF00D), 4),
                # no J-Link named: the one on USB, not one on the network
                ((), ("jlink", "usb", "", "999", 999), 4), ((), ("jlink", "usb", "", "123", 123), True)):
            with self.subTest(tree=tree_args, now=now):
                got, said = self.need(tree_args, tree_args, True, now=now)
                self.assertEqual(got, code, said)
                self.assertTrue(self.need(tree_args, tree_args, False, now=now)[
                                0], "to look is never refused")

    def test_a_window_that_does_not_say_where_it_is_changes_no_board(self):
        for silent in (TimeoutError("timed out"), uc_log_client.ControlError("no JSON line")):
            code, said = self.need(self.NET, self.NET, True, now=silent)
            self.assertEqual(code, 4)
            self.assertIn(
                "printer 300 has a window and does not say which probe it is on", said)
            self.assertEqual(self.need(self.NET, self.NET,
                             False, now=silent), (True, ""))
            self.assertEqual(self.need(
                self.NET, (*self.NET, "--disable_ui"), True, now=silent), (True, ""))

    def test_the_request_is_for_the_connection_looked_at(self):
        self.need(self.NET, self.NET, True)
        self.assertEqual(self.tree.changes, 0)
        self.need(self.NET, self.USB, True, now=(
            "probe", "address", "192.0.2.7", "", 0))
        self.assertEqual(self.tree.changes, 1)
        self.need(self.NET, (*self.NET, "--disable_ui"), True)
        self.assertIsNone(self.tree.changes)
        self.assertEqual(uc_log_client.req_flash(
            self.tree.changes), {"cmd": "flash"})
        self.assertEqual(uc_log_client.req_flash(0), {
                         "cmd": "flash", "changes": 0})
        self.assertEqual(uc_log_client.req_reset(True, 2), {
                         "cmd": "reset", "line": True, "changes": 2})

    def test_a_window_is_asked_again_and_one_that_hangs_once(self):
        """A command that watches a board for long sees a person connect to another probe."""
        now, asked = [100.0], []
        answers = [{"probe_serial": 0,
                    "connection": {"backend": "jlink", "by": "usb", "host": "", "probe": "A", "changes": 1}},
                   {"probe_serial": 0,
                    "connection": {"backend": "probe", "by": "search", "host": "", "probe": "b", "changes": 2}},
                   TimeoutError("timed out")]

        def answered(control, *_, **__):
            asked.append(control)
            answer = answers[len(asked) - 1]
            if isinstance(answer, Exception):
                raise answer
            return answer
        p = printer_row(300, ["uc_log_printer", "--probe",
                        "Started", "--log_dir", "/window/asked/again"])
        with unittest.mock.patch.object(printer, "request", answered), \
                unittest.mock.patch.object(printer.time, "monotonic", lambda: now[0]):
            self.assertEqual((p.where.probe, p.backend, p.probe,
                             len(asked)), ("A", "jlink", "A", 1))
            now[0] += printer.TOLD_SECONDS
            self.assertEqual((p.probe, p.usb_probe, len(asked)),
                             ("kvasir net:b", "", 2))
            for _ in range(3):
                now[0] += printer.TOLD_SECONDS
                self.assertEqual((p.probe, len(asked)), ("Started", 3))

    def test_status_shows_it(self):
        with tempfile.TemporaryDirectory() as b:
            Path(b, "CMakeCache.txt").write_text("")
            Path(b, "t.elf").write_text("")
            Path(b, "t.printer_args").write_text(
                "--device\nD\n--host\n192.0.2.7\n--backend\nprobe\n")
            log_dir = Path(b).resolve() / "rtt_log" / "t"
            rows = [printer_row(
                300, ["uc_log_printer", *self.USB, "--log_dir", str(log_dir), "--disable_ui"])]
            with unittest.mock.patch.object(printer, "printers", return_value=rows), \
                    unittest.mock.patch.object(printer, "probes_on_usb", return_value=[]), \
                    unittest.mock.patch.object(printer, "debug_probes_on_usb", return_value=[]), \
                    unittest.mock.patch.object(printer, "control_socket", return_value=None), \
                    unittest.mock.patch.object(printer, "print_printer"), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                commands.status(
                    None, types.SimpleNamespace(build=b, target="t", debug_probe=None, jlink=None, printer_bin=None))
        self.assertIn("ANOTHER PROBE: printer 300 serves t on the Kvasir probe on USB, and t is on the Kvasir probe "
                      "at 192.0.2.7 now - flash, reset and poke are refused through it", out.getvalue())

    def test_status_takes_this_call_s_probe(self):
        """`status B T --debug-probe W` as every other command with B T: a printer started on W by hand in a tree that
        names another probe is the one the next commands (with the same option) go through - no ANOTHER PROBE
        (before, the option was refused, "unrecognized arguments", and status said ANOTHER PROBE)."""
        args = kb.build_parser().parse_args(
            ["status", "B", "t", "--debug-probe", "usb"])
        self.assertEqual(args.debug_probe, "usb")
        with tempfile.TemporaryDirectory() as b:
            Path(b, "CMakeCache.txt").write_text("")
            Path(b, "t.elf").write_text("")
            Path(b, "t.printer_args").write_text(
                "--device\nD\n--host\n192.0.2.7\n--backend\nprobe\n")
            log_dir = Path(b).resolve() / "rtt_log" / "t"
            rows = [printer_row(
                300, ["uc_log_printer", *self.USB, "--log_dir", str(log_dir), "--disable_ui"])]
            with unittest.mock.patch.object(printer, "printers", return_value=rows), \
                    unittest.mock.patch.object(printer, "probes_on_usb", return_value=[]), \
                    unittest.mock.patch.object(printer, "debug_probes_on_usb", return_value=[]), \
                    unittest.mock.patch.object(printer, "control_socket", return_value=None), \
                    unittest.mock.patch.object(printer, "print_printer"), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                commands.status(None, types.SimpleNamespace(
                    build=b, target="t", debug_probe="usb", jlink=None, printer_bin=None))
        self.assertNotIn("ANOTHER PROBE", out.getvalue())
        self.assertIn("t in ", out.getvalue())


class DebugProbesListed(unittest.TestCase):
    """`status`: the Kvasir probes on USB come from sysfs (no tool opens a probe a printer holds), the ones on the
    network from the named tree's uc_log_probe_tool, and each shows the printers that sit on it."""

    def sysfs(self, root):
        for name, vendor, product_id, serial, product, interfaces in (
                ("1-10", "2e8a", "0009", "0badf00d", "Kvasir probe",
                 (("00", "ff", "4b"), ("01", "ff", "6b"))),
                # the same ids with another firmware: its interface 0 is not the probe's control channel
                ("1-11", "2e8a", "0009", "E661", "Board CDC",
                 (("00", "02", "00"), ("01", "0a", "00"))),
                ("1-12", "2e8a", "0009", "E662", "Vendor",
                 (("00", "ff", "00"), ("01", "ff", "4b"))),
                ("3-1", "1366", "0105", "000012345678", "J-Link", (("00", "ff", "ff"),))):
            dev = Path(root) / name
            dev.mkdir()
            for file, text in (("idVendor", vendor), ("idProduct", product_id), ("serial", serial),
                               ("product", product)):
                (dev / file).write_text(text + "\n")
            for number, cls, protocol in interfaces:
                interface = Path(root) / f"{name}:1.{int(number)}"
                interface.mkdir()
                for file, text in (("bInterfaceNumber", number), ("bInterfaceClass", cls),
                                   ("bInterfaceProtocol", protocol)):
                    (interface / file).write_text(text + "\n")

    def test_probes_on_usb_come_from_sysfs(self):
        with tempfile.TemporaryDirectory() as d:
            self.sysfs(d)
            self.assertEqual(printer.debug_probes_on_usb(Path(d)), [
                             ("0BADF00D", "Kvasir probe", "1-10")])
            self.assertEqual(printer.probes_on_usb(Path(d)), [
                             ("12345678", "J-Link", "")], "and no J-Link is one")

    def tool(self, directory, probes, code=0):
        tool = Path(directory, "uc_log_probe_tool")
        tool.write_text(f"#!{sys.executable}\nimport sys\n"
                        f"assert sys.argv[1:] == ['list', '--json'], sys.argv\n"
                        f"print({json.dumps({'probes': probes})!r})\nsys.exit({code})\n")
        tool.chmod(0o755)
        return tool

    NET = {"on": "net", "serial": "0BADF00D", "name": "bench-probe", "address": "192.0.2.7", "control_port": 15373,
           "stream_port": 15374, "sessions": 2, "build": "fw 1", "same_protocol": True}

    def test_probes_on_the_network_come_from_the_tree_s_tool(self):
        with tempfile.TemporaryDirectory() as d:
            usb_row = {"on": "usb", "serial": "0BADF00D",
                       "where": "bus 1 port 10", "product": "Kvasir probe"}
            self.assertEqual(printer.debug_probes_on_net(
                self.tool(d, [self.NET, usb_row])), [self.NET])
            self.assertEqual(printer.debug_probes_on_net(self.tool(d, [])), [])
            self.assertIsNone(printer.debug_probes_on_net(
                self.tool(d, [self.NET], code=1)), "a tool that fails")
            self.assertIsNone(printer.debug_probes_on_net(
                Path(d, "not_built")), "no tool built")

    def test_one_probe_on_usb_and_on_the_network_is_one_probe(self):
        other = dict(self.NET, serial="12345678", name="other",
                     address="192.0.2.8", sessions=0, same_protocol=False)
        found = printer.debug_probes(
            [("0BADF00D", "Kvasir probe", "1-10")], [self.NET, other])
        self.assertEqual([(p.serial, p.usb, p.address, p.sessions, p.same_protocol) for p in found],
                         [("0BADF00D", "1-10", "192.0.2.7", 2, True), ("12345678", "", "192.0.2.8", 0, False)])
        only_usb = printer.debug_probes(
            [("0BADF00D", "Kvasir probe", "1-10")], None)
        self.assertEqual([(p.serial, p.usb, p.address, p.sessions)
                         for p in only_usb], [("0BADF00D", "1-10", "", None)])

    def test_two_probes_that_tell_no_serial_number_are_two(self):
        newer = [dict(self.NET, serial="", name=name, address=address, same_protocol=False)
                 for name, address in (("a", "192.0.2.8"), ("b", "192.0.2.9"))]
        self.assertEqual([(p.serial, p.name, p.address) for p in printer.debug_probes([], newer)],
                         [("", "a", "192.0.2.8"), ("", "b", "192.0.2.9")])
        said = "\n".join(self.status([], [], newer))
        self.assertIn(
            "Kvasir probe (serial number not known): at 192.0.2.9 as b", said)

    def status(self, running, usb, net):
        rows = [printer_row(100 + i, ["uc_log_printer", *argv])
                for i, argv in enumerate(running)]
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()) as out, \
                unittest.mock.patch.object(printer, "print_printer", lambda p: print(f"    printer {p.pid}")):
            commands.kvasir_status(rows, self.tool(
                d, net) if net is not None else None, on_usb=lambda: usb)
        return out.getvalue().splitlines()

    def test_status_lists_them_with_the_printers_on_them(self):
        usb = [("0BADF00D", "Kvasir probe", "1-10")]
        other = dict(self.NET, serial="12345678", name="other",
                     address="192.0.2.8", sessions=0, same_protocol=False)
        self.assertEqual(self.status([("--host", "192.0.2.7:15373", "--backend", "probe"),
                                      ("--probe", "Some J-Link"),
                                      ("--backend", "probe", "--usb_probe", "any"),
                                      ("--probe", "other", "--backend", "probe"),
                                      ("--host", "192.0.2.99", "--backend", "probe")], usb, [self.NET, other]), [
            "1 Kvasir probe(s) on USB, 2 answering a search",
            "Kvasir probe 0BADF00D: on USB (1-10); at 192.0.2.7 as bench-probe, 2 session(s) open, firmware fw 1",
            "    printer 100",
            "    printer 102",
            "Kvasir probe 12345678: at 192.0.2.8 as other, 0 session(s) open, firmware fw 1 - ANOTHER PROTOCOL than "
            "this tree's uc_log_probe_tool: build the tree if the probe was updated since, else update the probe's "
            "firmware",
            "    printer 103",
            "Kvasir probe (host:192.0.2.99), not found:",
            "    printer 104"])

    def test_status_without_a_tree_shows_usb_alone(self):
        self.assertEqual(self.status([], [("0BADF00D", "Kvasir probe", "1-10")], None), [
            "1 Kvasir probe(s) on USB, the network not searched (name a tree with uc_log_probe_tool built: cmake "
            "--build BUILD --target uc_log_probe_tool)",
            "Kvasir probe 0BADF00D: on USB (1-10): no printer on it"])

    def test_a_network_probe_not_searched_for_is_not_said_not_found(self):
        self.assertEqual(self.status([("--host", "192.0.2.99", "--backend", "probe"),
                                      ("--backend", "probe", "--usb_probe", "any")], [], None), [
            "0 Kvasir probe(s) on USB, the network not searched (name a tree with uc_log_probe_tool built: cmake "
            "--build BUILD --target uc_log_probe_tool)",
            "Kvasir probe (host:192.0.2.99), not looked for (the network not searched):",
            "    printer 100",
            "Kvasir probe (usb), not found:",
            "    printer 101"])

    def test_no_probe_and_no_printer_on_one_says_nothing(self):
        self.assertEqual(self.status(
            [("--probe", "Some J-Link")], [], None), [])
        self.assertEqual(self.status([], [], []), [])

    def test_the_one_probe_a_search_finds_is_the_one_an_unnamed_printer_has(self):
        lines = self.status([("--backend", "probe")], [], [self.NET])
        self.assertEqual(lines[1:], ["Kvasir probe 0BADF00D: at 192.0.2.7 as bench-probe, 2 session(s) open, "
                                     "firmware fw 1", "    printer 100"])
        two = self.status([("--backend", "probe")], [],
                          [self.NET, dict(self.NET, serial="12345678")])
        self.assertEqual(two[-2:], ["Kvasir probe (net), not found:", "    printer 100"],
                         "two answer: which one it took is not in its argv")

    def status_with_refused_printer(self, net, replaced=False, connected=False, halted=False, says=None):
        """`status` with one printer on the probe on USB, whose control socket answers: it is not connected, and its
        last messages hold the refusal of a probe of another schema."""
        said = [{"time": "", "level": "error", "text": text} for text in (
            ["the probe's firmware and this program speak different versions of the probe protocol (their Wire.hpp "
             "differs)"] if says is None else says)]
        status = {"cmd": "status", "running": connected, "halted": halted, "flashing": False, "sessions": 0,
                  "errors": 1, "backend": "probe", "probe_serial": 0, "firmware": {"state": "unchecked"}}
        with tempfile.TemporaryDirectory() as d:
            row = printer_row(
                100, ["uc_log_printer", "--backend", "probe", "--usb_probe", "any", "--log_dir", d])
            sock = uc_log_client.control_socket_path(Path(d))
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(server.close)
            server.bind(str(sock))
            with contextlib.redirect_stdout(io.StringIO()) as out, \
                    unittest.mock.patch.object(printer, "request", lambda _control, req, *_: {
                        "status": status, "messages": {"cmd": "messages", "messages": said}}[req["cmd"]]), \
                    unittest.mock.patch.object(printer, "binary_replaced", lambda _pid: replaced):
                commands.kvasir_status([row], self.tool(d, net) if net is not None else None,
                                       on_usb=lambda: [("0BADF00D", "Kvasir probe", "1-10")])
        return out.getvalue()

    HINT = "IT AND ITS PROBE SPEAK DIFFERENT VERSIONS OF THE PROBE PROTOCOL: "
    AGAIN = "end it and start it again (printer stop, then printer start, which builds it)"

    def test_a_printer_older_than_its_probe_is_told_to_start_again(self):
        """The probe was updated: with the tree built since, its tool speaks the probe's version, or its printer is
        another file than the one that runs."""
        for text in (self.status_with_refused_printer([self.NET]),
                     self.status_with_refused_printer(None, replaced=True),
                     self.status_with_refused_printer([dict(self.NET, same_protocol=False)], replaced=True)):
            self.assertIn(
                f"{self.HINT}{self.AGAIN}; if that does not help, update the probe's firmware", text)

    def test_a_printer_and_a_tool_that_both_differ_from_the_probe_are_told_both_ways(self):
        """The probe was updated and the tree not built since: its tool is as old as its printer. A probe nobody
        updated behind a newer tree looks the same - so neither is called the older one, at the probe or below."""
        for net in ([dict(self.NET, same_protocol=False)], None):
            text = self.status_with_refused_printer(net)
            self.assertIn(f"{self.HINT}if the probe was updated since this printer was built, {self.AGAIN}; "
                          "else update the probe's firmware (`just update` in its checkout)", text)
            self.assertNotIn("OLDER", text)
        self.assertIn("ANOTHER PROTOCOL than this tree's uc_log_probe_tool: build the tree if the probe was updated "
                      "since, else update the probe's firmware",
                      self.status_with_refused_printer([dict(self.NET, same_protocol=False)]))

    def test_a_printer_that_is_connected_or_quiet_for_another_reason_has_no_hint(self):
        for case in ({"connected": True}, {"halted": True}, {"says": ["no answer"]}, {"says": []}):
            text = self.status_with_refused_printer([self.NET], **case)
            self.assertIn("printer 100", text)
            for word in (self.HINT, "start it again", "just update"):
                self.assertNotIn(word, text, f"{case}")

    def test_a_program_built_again_since_it_started(self):
        with tempfile.TemporaryDirectory() as d:
            program = Path(d, "program")
            shutil.copy(shutil.which("cat"), program)
            # until its input ends; its answer first: Popen (posix_spawn) returns while /proc/PID/exe can still name python
            with subprocess.Popen([program], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as running:
                running.stdin.write(b"up\n")
                running.stdin.flush()
                self.assertEqual(running.stdout.readline(), b"up\n")
                self.assertFalse(printer.binary_replaced(running.pid))
                again = Path(d, "again")
                shutil.copy(shutil.which("cat"), again)
                again.replace(program)      # as a linker leaves it
                self.assertTrue(printer.binary_replaced(running.pid))
                running.stdin.close()   # and it ends
            self.assertFalse(printer.binary_replaced(
                running.pid), "no such process")

    def test_the_refusal_is_the_printer_s_own_words(self):
        """The hint goes by the text of uc_log's refusal: a reworded one has to be reworded here."""
        source = (Path(__file__).resolve(
        ).parents[1] / "uc_log/host/uc_log/probe/Client.hpp").read_text()
        joined = re.sub(r'"\s*"', "", source)
        self.assertIn(printer.OTHER_PROTOCOL, joined)

    def test_the_j_link_part_of_status_leaves_out_the_printers_on_debug_probes(self):
        rows = [printer_row(100, ["uc_log_printer", "--backend", "probe", "--usb_probe", "any"]),
                printer_row(101, ["uc_log_printer", "--probe", "Some J-Link"])]
        with unittest.mock.patch.object(printer, "printers", return_value=rows), \
                unittest.mock.patch.object(printer, "probes_on_usb", return_value=[]), \
                unittest.mock.patch.object(printer, "debug_probes_on_usb", return_value=[]), \
                unittest.mock.patch.object(printer, "print_printer", lambda p: print(f"    printer {p.pid}")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            commands.status(None, types.SimpleNamespace(
                build=None, target=None))
        self.assertEqual(out.getvalue().splitlines(), [
            "0 J-Link probe(s) on USB, 2 printer(s) running",
            "probe Some J-Link:",
            "    printer 101",
            "0 Kvasir probe(s) on USB, the network not searched (name a tree with uc_log_probe_tool built: cmake "
            "--build BUILD --target uc_log_probe_tool)",
            "Kvasir probe (usb), not found:",
            "    printer 100"])


class MessagesFiltered(unittest.TestCase):
    """`messages --errors` / `--grep` with `--last N`: the newest N that match, not those among the newest N
    messages (an error behind ten status lines was "no status messages")."""
    KEPT = ([f"2000-01-01T00:00:{i:02}.000Z [error] error {i}" for i in range(5)]
            + [f"2000-01-01T00:01:{i:02}.000Z [status] firmware matches x (build {i})" for i in range(3)]
            + [f"2000-01-01T00:02:{i:02}.000Z [tool] fine {i}" for i in range(20)])

    def run_messages(self, **given):
        args = types.SimpleNamespace(
            **({"last": 50, "errors": False, "grep": None} | given))
        asked = []

        def kept(_tree, count):
            asked.append(count)
            return self.KEPT[-count:]
        with unittest.mock.patch.object(printer, "status_messages", kept), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            commands.messages(types.SimpleNamespace(tree=None), args)
        return out.getvalue().splitlines(), asked

    def test_the_newest_errors_however_many_messages_follow_them(self):
        lines, _ = self.run_messages(last=3, errors=True)
        self.assertEqual([l.rsplit(" ", 1)[-1]
                         for l in lines], ["2", "3", "4"])

    def test_the_newest_matching_lines(self):
        lines, _ = self.run_messages(last=2, grep="firmware")
        self.assertEqual([l.rsplit(" ", 1)[-1] for l in lines], ["1)", "2)"])

    def test_without_a_filter_the_newest_n_are_asked_for(self):
        lines, asked = self.run_messages(last=4)
        self.assertEqual((len(lines), asked), (4, [4]))


class PrinterBinaryOverride(unittest.TestCase):
    """--printer-bin: that printer is started as it is - the tree's printer is not built."""

    def test_the_override_is_started_and_not_built(self):
        with tempfile.TemporaryDirectory() as b:
            tree = TreeSettings.tree(None, b)
            tree.device, tree.swd_speed, tree.host, tree.probe = "D", "4000", "", ""
            tree.log_dir, tree.printer_bin = Path(b, "log"), sys.executable
            runs = []

            def run(cmd, **_kw):
                runs.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            started = []

            class Proc:
                pid = 7

                def __init__(self, cmd, **_kw):
                    started.append(cmd)

                def poll(self):
                    return None

            with unittest.mock.patch.object(subprocess, "run", run), \
                    unittest.mock.patch.object(subprocess, "Popen", Proc), \
                    unittest.mock.patch.object(printer, "control_socket", return_value=None), \
                    unittest.mock.patch.object(printer, "printers", return_value=[]), \
                    unittest.mock.patch.object(time, "sleep"):
                self.assertEqual(printer.start_printer(tree), 7)
            self.assertFalse([c for c in runs if "cmake" in c],
                             "the tree's printer is not built")
            self.assertEqual(started[0][0], sys.executable,
                             "it is the printer started")


class PrinterBuildSaid(unittest.TestCase):
    """`printer start` builds the printer first: quiet while that is short, said once it takes longer."""

    def start(self, slow: bool):
        """start_printer with a build during which the timer of the note goes off (`slow`) or does not."""
        order = []

        class Timer:
            def __init__(self, interval, function, args=()):
                self.interval, self.function, self.args, self.running = interval, function, args, False
                self.daemon = False
                timers.append(self)

            def start(self):
                self.running = True

            def cancel(self):
                self.running = False

        timers = []

        def run(cmd, **_kw):
            if "cmake" in cmd:
                order.append("build begins")
                if slow and timers and timers[0].running:
                    timers[0].function(*timers[0].args)
                order.append("build ends")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        class Proc:
            pid = 7

            def __init__(self, _cmd, **_kw):
                order.append("printer started")

            def poll(self):
                return None

        with tempfile.TemporaryDirectory() as b:
            exe = Path(b, printer.PRINTER)
            exe.parent.mkdir(parents=True)
            exe.touch()
            Path(b, "t.printer_args").write_text(
                "--device\nD\n--log_dir\nlog\n")
            tree = TreeSettings.tree(None, b)
            tree.device, tree.swd_speed, tree.host, tree.probe = "D", "4000", "", ""
            tree.log_dir = Path(b, "log")
            with unittest.mock.patch.object(threading, "Timer", Timer), \
                    unittest.mock.patch.object(subprocess, "run", run), \
                    unittest.mock.patch.object(subprocess, "Popen", Proc), \
                    unittest.mock.patch.object(printer, "note", order.append), \
                    unittest.mock.patch.object(printer, "control_socket", return_value=None), \
                    unittest.mock.patch.object(printer, "printers", return_value=[]), \
                    unittest.mock.patch.object(time, "sleep"):
                self.assertEqual(printer.start_printer(tree), 7)
        return order, timers

    def test_a_build_that_takes_longer_is_said_while_it_runs(self):
        order, timers = self.start(slow=True)
        self.assertEqual(len(order), 4, order)
        self.assertEqual((order[0], order[2], order[3]),
                         ("build begins", "build ends", "printer started"))
        self.assertIn("building the printer", order[1])
        self.assertEqual([t.interval for t in timers], [2.0])

    def test_an_up_to_date_printer_is_started_without_a_word(self):
        order, timers = self.start(slow=False)
        self.assertEqual(
            order, ["build begins", "build ends", "printer started"])
        self.assertFalse(timers[0].running,
                         "the note is taken back at the build's end")


class PrinterStop(unittest.TestCase):
    """`printer stop` returns once the printer is gone (and with it its hold on the probe); one that does not go is an
    error, not a success."""

    def run_stop(self, gone_after: int | None):
        with tempfile.TemporaryDirectory() as b:
            tree = TreeSettings.tree(None, b)
            tree.log_dir = Path(b, "log")
            looks = {"n": 0}

            def process(pid):
                self.assertEqual(pid, 4242)
                looks["n"] += 1
                return object() if gone_after is None or looks["n"] <= gone_after else None
            clock = iter(range(0, 1000))
            args = types.SimpleNamespace(
                build=b, target="t", confirm=False, take_over=False)
            with unittest.mock.patch.object(printer, "printers", return_value=[printer_row(4242, ["p", "--disable_ui", "--log_dir", str(tree.log_dir)])]), \
                    unittest.mock.patch.object(os, "kill") as kill, \
                    unittest.mock.patch.object(owners, "process", process), \
                    unittest.mock.patch.object(time, "sleep"), \
                    unittest.mock.patch.object(time, "monotonic", lambda: next(clock) * 0.05), \
                    contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                try:
                    commands.printer_stop(fake_session(tree), args)
                    code = 0
                except SystemExit as e:
                    code = e.code
            kill.assert_called_once()
            return code, out.getvalue() + err.getvalue(), looks["n"]

    def test_waits_until_gone(self):
        code, text, looks = self.run_stop(gone_after=5)
        self.assertEqual(code, 0)
        self.assertIn("stopped printer 4242", text)
        self.assertGreater(looks, 5)

    def test_one_that_stays_is_an_error(self):
        code, text, _ = self.run_stop(gone_after=None)
        self.assertNotEqual(code, 0)
        self.assertIn("still exiting", text)

    def test_one_that_ended_unwaited_for_is_gone(self):
        """In a container process 1 may wait for nobody: an ended printer keeps its /proc entry there."""
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
        try:
            self.assertTrue(printer.runs(child.pid))
            child.stdin.close()
            # ended, and left as it is
            os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
            self.assertTrue(Path(f"/proc/{child.pid}").exists())
            self.assertFalse(printer.runs(child.pid))
            self.assertFalse(printer_row(child.pid, ["p"]).alive())
            self.assertTrue(printer.stop_pid(child.pid))
        finally:
            child.wait()


class NoSecondPrinter(unittest.TestCase):
    """A command never starts a printer beside one that serves the target but does not answer yet: it waits for that
    one's socket and uses it, or refuses."""

    def tree(self, b):
        tree = TreeSettings.tree(None, b)
        tree.log_dir = Path(b, "log")
        return tree

    def test_a_starting_printer_is_waited_for_and_used(self):
        with tempfile.TemporaryDirectory() as b:
            tree = self.tree(b)
            answers = iter([None, None, Path(b, "sock")])
            with unittest.mock.patch.object(printer, "control_socket", lambda t: next(answers)), \
                    unittest.mock.patch.object(printer, "printers", return_value=[printer_row(os.getpid(), ["p", "--log_dir", str(tree.log_dir)])]), \
                    unittest.mock.patch.object(printer, "start_printer") as start, \
                    unittest.mock.patch.object(time, "sleep"):
                self.assertEqual(printer.need_printer(
                    tree, "t"), Path(b, "sock"))
                start.assert_not_called()

    def test_one_that_never_answers_is_refused_not_doubled(self):
        with tempfile.TemporaryDirectory() as b:
            tree = self.tree(b)
            clock = iter(range(0, 100))
            with unittest.mock.patch.object(printer, "control_socket", return_value=None), \
                    unittest.mock.patch.object(printer, "printers", return_value=[printer_row(os.getpid(), ["p", "--log_dir", str(tree.log_dir)])]), \
                    unittest.mock.patch.object(printer, "start_printer") as start, \
                    unittest.mock.patch.object(time, "sleep"), \
                    unittest.mock.patch.object(time, "monotonic", lambda: next(clock)), \
                    contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as e:
                printer.need_printer(tree, "t")
            start.assert_not_called()
            self.assertEqual(e.exception.code, 4)
            self.assertIn("not starting a second one", err.getvalue())


def printer_row(pid: int, argv: list[str], cwd: Path | None = None):
    """A row of printer.printers() for a printer started with argv."""
    return printer.Printer(pid, argv, 1.0, cwd)


class PrinterOfTarget(unittest.TestCase):
    """A target's printers are the ones on its own log directory: `x_release` is not served by `x_release_log`'s
    printer, although the one log directory is a prefix of the other."""

    def trees(self, b):
        def tree(target):
            t = TreeSettings.tree(None, b)
            t.target = target
            t.log_dir = Path(b, "rtt_log", target).resolve()
            return t
        return tree("x_release"), tree("x_release_log")

    def stop(self, b, tree, rows):
        args = types.SimpleNamespace(
            build=b, target=tree.target, confirm=False, take_over=False)
        with unittest.mock.patch.object(printer, "printers", return_value=rows), \
                unittest.mock.patch.object(os, "kill") as kill, \
                unittest.mock.patch.object(time, "sleep"), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                commands.printer_stop(fake_session(tree), args)
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue() + err.getvalue(), kill

    def test_stop_leaves_a_headless_printer_of_the_longer_name(self):
        with tempfile.TemporaryDirectory() as b:
            mine, other = self.trees(b)
            code, text, kill = self.stop(b, mine, [printer_row(
                4242, ["p", "--disable_ui", "--log_dir", str(other.log_dir)])])
            kill.assert_not_called()
            self.assertEqual(code, 0)
            self.assertIn("no printer of this target is running", text)

    def test_stop_is_not_refused_by_a_window_of_the_longer_name(self):
        with tempfile.TemporaryDirectory() as b:
            mine, other = self.trees(b)
            code, text, kill = self.stop(b, mine, [printer_row(
                4242, ["p", "--log_dir", str(other.log_dir)])])
            kill.assert_not_called()
            self.assertEqual(code, 0, text)

    def test_need_printer_does_not_wait_for_the_longer_name(self):
        with tempfile.TemporaryDirectory() as b:
            mine, other = self.trees(b)
            clock = iter(range(0, 100))
            started = []

            def start_printer(tree):
                started.append(tree)
                return os.getpid()
            # only the printer started for x_release answers on x_release's socket
            with unittest.mock.patch.object(printer, "control_socket", lambda t: Path(b, "sock") if started else None), \
                    unittest.mock.patch.object(printer, "printers", return_value=[printer_row(
                        os.getpid(), ["p", "--disable_ui", "--log_dir", str(other.log_dir)])]), \
                    unittest.mock.patch.object(printer, "start_printer", side_effect=start_printer) as start, \
                    unittest.mock.patch.object(printer, "_started_here", []), \
                    unittest.mock.patch.object(atexit, "register"), \
                    unittest.mock.patch.object(time, "sleep"), \
                    unittest.mock.patch.object(time, "monotonic", lambda: next(clock)), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                try:
                    control = printer.need_printer(mine, "t")
                except SystemExit as e:
                    self.fail(f"refused (exit {e.code}): {err.getvalue()}")
            start.assert_called_once_with(mine)
            self.assertEqual(control, Path(b, "sock"))

    def test_stop_finds_its_own_printer_through_a_symlink_and_a_relative_log_dir(self):
        with tempfile.TemporaryDirectory() as b:
            _, other = self.trees(b)
            Path(b, "link").symlink_to(b)
            rows = [printer_row(4242, ["p", "--disable_ui", "--log_dir", str(Path(b, "link", "rtt_log", other.target))]),
                    printer_row(4343, ["p", "--disable_ui", f"--log_dir=rtt_log/{other.target}"], Path(b, "link"))]
            with unittest.mock.patch.object(printer.Printer, "alive", lambda p: False):
                code, text, kill = self.stop(b, other, rows)
            self.assertEqual(code, 0, text)
            self.assertEqual(
                sorted(c.args[0] for c in kill.call_args_list), [4242, 4343])


class PrinterRecord(unittest.TestCase):
    """printer.Printer reads a printer's options from its argv, never from a space-joined command line."""

    def test_a_probe_nickname_with_spaces_stays_whole(self):
        p = printer_row(1, ["/x/uc_log_printer", "--probe",
                        "Probe One", "--log_dir", "/d"])
        self.assertEqual(p.probe, "Probe One")
        self.assertEqual(printer_row(
            1, ["/x/uc_log_printer", "--probe", "A --B", "--disable_ui"]).probe, "A --B")

    def test_host_any_usb_and_window(self):
        p = printer_row(1, ["/x/uc_log_printer", "--host",
                        "192.0.2.10", "--disable_ui"])
        self.assertEqual(p.probe, "ip:192.0.2.10")
        self.assertFalse(p.has_window)
        q = printer_row(1, ["/x/uc_log_printer"])
        self.assertEqual(q.probe, "(any usb)")
        self.assertTrue(q.has_window)
        self.assertIsNone(q.log_dir)

    def test_log_dir_forms(self):
        with tempfile.TemporaryDirectory() as b:
            b = Path(b).resolve()
            Path(b, "link").symlink_to(b)
            self.assertEqual(printer_row(
                1, ["p", "--log_dir=/a/b"]).log_dir, Path("/a/b"))
            self.assertEqual(printer_row(
                1, ["p", "--log_dir", "rtt_log/t"], b).log_dir, b / "rtt_log" / "t")
            self.assertEqual(printer_row(1, ["p", "--log_dir", str(b / "link" / "rtt_log" / "t")]).log_dir,
                             b / "rtt_log" / "t")

    def test_from_proc(self):
        with tempfile.TemporaryDirectory() as b:
            proc = Path(b, "123")
            proc.mkdir()
            (proc / "cmdline").write_bytes(b"/x/build/uc_log_printer\0--probe\0Probe One\0--log_dir\0rtt_log/t\0")
            (proc / "cwd").symlink_to(b)
            p = printer.Printer.from_proc(proc)
            self.assertEqual(p.pid, 123)
            self.assertEqual(p.argv, [
                             "/x/build/uc_log_printer", "--probe", "Probe One", "--log_dir", "rtt_log/t"])
            self.assertEqual(p.probe, "Probe One")
            self.assertEqual(p.log_dir, Path(b).resolve() / "rtt_log" / "t")
            (proc / "cmdline").write_bytes(b"/usr/bin/python3\0uc_log_printer\0")
            self.assertIsNone(printer.Printer.from_proc(proc))

    def test_only_a_program_named_like_the_printer_is_one(self):
        """uc_log_probe_tool runs from the printer's host build directory, .../uc_log_printer_host_build/: taken for
        a printer by its path, a flash through it held every USB J-Link for other sessions (a "printer" with a
        window on any J-Link) and made `cycle` refuse."""
        with tempfile.TemporaryDirectory() as b:
            proc = Path(b, "4242")
            proc.mkdir()
            (proc / "cwd").symlink_to(b)
            host_build = b"/t/build/kvasir_uc_log/uc_log_printer_host_build/"
            (proc / "cmdline").write_bytes(host_build + b"uc_log_probe_tool\0flash\0--args_file\0"
                                           b"/t/build/app_sanitize.printer_args\0")
            self.assertIsNone(printer.Printer.from_proc(
                proc), "the probe's one-shot tool is no printer")
            self.assertEqual(Path(printer.PROBE_TOOL).parent, Path(printer.PRINTER).parent,
                             "the tool is built beside the printer: its path names the printer")
            for program in (host_build + b"uc_log_printer", b"/x/frozen/uc_log_printer", b"uc_log_printer",
                            b"/x/uc_log_printer_frozen"):
                (proc / "cmdline").write_bytes(program + b"\0--probe\0Probe One\0")
                self.assertEqual(printer.Printer.from_proc(
                    proc).probe, "Probe One", program)


class ShortPath(unittest.TestCase):
    def tree(self, cache):
        with tempfile.TemporaryDirectory() as b:
            Path(b, "CMakeCache.txt").write_text(cache)
            Path(b, "t.elf").touch()
            Path(b, "t.printer_args").write_text("--device\nD\n")
            return trees.Tree(b, "t")

    def test_paths_are_shown_from_the_directory_above_the_source(self):
        tree = self.tree("CMAKE_HOME_DIRECTORY:INTERNAL=/src/work/firmware\n")
        self.assertEqual(tree.short_path(
            "/src/work/firmware/src/main.cpp"), "firmware/src/main.cpp")
        self.assertEqual(tree.short_path(
            "/src/work/sdk/src/a.hpp"), "sdk/src/a.hpp")
        self.assertEqual(tree.short_path(
            "/usr/include/c++/v1/vector"), "/usr/include/c++/v1/vector")
        self.assertEqual(tree.short_path(
            "/src/workshop/x.cpp"), "/src/workshop/x.cpp")

    def test_without_a_source_directory_the_path_stays_whole(self):
        self.assertEqual(self.tree("").short_path("/a/b.cpp"), "/a/b.cpp")


class RamImage(unittest.TestCase):
    """A RAM_ONLY image goes through a printer only when that one starts it (--ram_image)."""

    def test_the_printer_options_tell(self):
        with tempfile.TemporaryDirectory() as b:
            self.assertFalse(TreeSettings.tree(None, b, args=(
                "--device", "D", "--hex_file", "t.hex")).ram_image())
        with tempfile.TemporaryDirectory() as b:
            self.assertTrue(TreeSettings.tree(None, b, args=(
                "--device", "D", "--ram_image")).ram_image())

    def guard(self, status, ram_image=True):
        tree = type("Tree", (), {
                    "ram_image": lambda self: ram_image, "build": "b", "target": "t"})()
        err = io.StringIO()
        with unittest.mock.patch.object(printer, "request", lambda control, req: status), \
                contextlib.redirect_stderr(err):
            try:
                printer.need_ram_image_printer(
                    tree, Path("control.sock"), "flash")
            except SystemExit as e:
                return e.code, err.getvalue()
        return 0, err.getvalue()

    def test_a_printer_that_starts_ram_images_is_used(self):
        self.assertEqual(self.guard({"ram_image": True}), (0, ""))

    def test_an_ordinary_image_needs_nothing(self):
        self.assertEqual(self.guard({}, ram_image=False), (0, ""))

    def test_a_printer_started_without_the_flag_is_refused(self):
        code, text = self.guard({"ram_image": False})
        self.assertEqual(code, 4)
        self.assertIn("started without --ram_image", text)


class ChipPlugin(unittest.TestCase):
    def tree(self, chip_root):
        return type("Tree", (), {"chip_root": chip_root})()

    def listing(self, chip_root):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            commands.chip_cmd(fake_session(self.tree(chip_root)),
                              type("Args", (), {"build": "b", "target": "t", "rest": []})())
        return out.getvalue()

    def test_a_chips_commands_are_listed(self):
        with tempfile.TemporaryDirectory() as root:
            Path(root, "tools").mkdir()
            Path(root, "tools", "kvasir_bench_chip.py").write_text(
                "def commands():\n    return {'xyz': ('does xyz', lambda p: None, lambda b, a: None)}\n")
            self.assertIsNotNone(commands.load_chip_plugin(self.tree(root)))
            self.assertIn("xyz        does xyz", self.listing(root))

    def test_no_file_no_commands(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertIsNone(commands.load_chip_plugin(self.tree(root)))
            self.assertIn("no chip commands", self.listing(root))
        self.assertIsNone(commands.load_chip_plugin(self.tree("")))


class CoverageManifest(unittest.TestCase):
    """assemble_profraw: Kvasir::Coverage's manifest (12-byte pieces on the target) into the .profraw bytes."""

    @staticmethod
    def manifest(pieces, header, magic=coverage_data.COVERAGE_MAGIC, status=0):
        raw = bytearray(struct.pack(
            "<4I", magic, status, len(pieces), len(header)))
        for p in pieces:
            raw += struct.pack("<3I", *p)
        raw += bytes(16 + 12 * coverage_data.COVERAGE_PIECES - len(raw))
        raw += bytes(((len(raw) + 7) & ~7) - len(raw)) + header
        return bytes(raw)

    def test_pieces_in_order(self):
        flash = {0x10001000: b"RECORDS!", 0x10002000: b"names"}
        ram = {0x20000100: b"\x00\xff\x00"}
        raw = self.manifest([(0, 4, 2), (0x10001000, 8, 0), (0, 2, 1), (0x20000100, 3, 0), (0x10002000, 5, 0),
                             (4, 2, 2)], b"HEADxy")
        reads = []

        def live(address, length):
            reads.append(address)
            return ram[address][:length]

        out = coverage_data.assemble_profraw(
            raw, lambda a, n: flash.get(a, None) and flash[a][:n], live)
        self.assertEqual(out, b"HEAD" + b"RECORDS!" +
                         b"\0\0" + b"\x00\xff\x00" + b"names" + b"xy")
        # only the counters come from the board
        self.assertEqual(reads, [0x20000100])

    def test_refuses_an_empty_or_failed_manifest(self):
        with self.assertRaisesRegex(ValueError, "not run Kvasir::Coverage"):
            coverage_data.assemble_profraw(self.manifest(
                [], b"", magic=0), lambda a, n: None, lambda a, n: b"")
        with self.assertRaisesRegex(ValueError, "reported 1"):
            coverage_data.assemble_profraw(self.manifest(
                [], b"", status=1), lambda a, n: None, lambda a, n: b"")


def tiny_elf(sections, symbols=()):
    """A little-endian ELF32 image: `sections` are (name, sh_flags, address, load address, bytes), each in a PT_LOAD
    segment of its own, followed by .shstrtab - and, with `symbols` (name, address, size, STT_ type, the index in
    `sections` it lies in), by .strtab and .symtab."""
    names = b"\0"
    name_at = []
    for (name, *_rest) in sections:
        name_at.append(len(names))
        names += name.encode() + b"\0"
    shstrtab_name = len(names)
    names += b".shstrtab\0"
    strings, symtab = b"\0", bytes(16)
    for (name, address, size, kind, section) in symbols:
        symtab += struct.pack("<IIIBBH", len(strings),
                              address, size, 0x10 | kind, 0, section + 1)
        strings += name.encode() + b"\0"
    phoff = 52
    data_at = phoff + 32 * len(sections)
    blob, offsets = b"", []
    for (*_rest, data) in sections:
        offsets.append(data_at + len(blob))
        blob += data + bytes(-len(data) % 4)
    names_at = data_at + len(blob)
    strings_at = names_at + len(names)
    symtab_at = strings_at + len(strings) + \
        (-(strings_at + len(strings)) % 4)
    shoff = symtab_at + len(symtab)
    shstrndx = len(sections) + 1
    shnum = shstrndx + 3
    out = bytearray(b"\x7fELF\x01\x01\x01" + bytes(9))
    out += struct.pack("<HHIIIIIHHHHHH", 2, 40, 1, 0, phoff,
                       shoff, 0, 52, 32, len(sections), 40, shnum, shstrndx)
    for (_name, _flags, address, lma, data), at in zip(sections, offsets):
        out += struct.pack("<8I", 1, at, address, lma,
                           len(data), len(data), 5, 4)
    out += blob + names + strings
    out += bytes(symtab_at - len(out)) + symtab
    out += bytes(40)
    for (_name, flags, address, _lma, data), at, n in zip(sections, offsets, name_at):
        out += struct.pack("<10I", n, 1, flags, address,
                           at, len(data), 0, 0, 4, 0)
    out += struct.pack("<10I", shstrtab_name, 3, 0, 0,
                       names_at, len(names), 0, 0, 1, 0)
    out += struct.pack("<10I", 0, 3, 0, 0,
                       strings_at, len(strings), 0, 0, 1, 0)
    out += struct.pack("<10I", 0, 2, 0, 0, symtab_at,
                       len(symtab), shstrndx + 1, 1, 4, 16)
    return bytes(out)


class CoverageImageOrBoard(unittest.TestCase):
    """coverage takes a piece from the ELF only where the board holds exactly the ELF's bytes: a section that runs
    where it is loaded and is not writable. Decided from the section, never from its address."""

    @staticmethod
    def reader(sections):
        return coverage_data.image_reader(kvasir_elf.Elf(tiny_elf(sections)).resident())

    ALLOC, WRITE = 0x2, 0x1

    def test_records_in_flash_come_from_the_image(self):
        read = self.reader(
            [("__llvm_prf_data", self.ALLOC, 0x10001000, 0x10001000, b"RECORDS!")])
        self.assertEqual(read(0x10001002, 4), b"CORD")

    def test_counters_copied_to_ram_are_read_live(self):
        # .data: runs in RAM, loaded from flash, writable - neither address is the image's to answer
        read = self.reader(
            [(".data", self.ALLOC | self.WRITE, 0x20000100, 0x10002000, b"\0\0\0\0")])
        self.assertIsNone(read(0x20000100, 4))
        self.assertIsNone(read(0x10002000, 4))

    def test_writable_memory_below_0x20000000_is_read_live(self):
        # RAM at a low address (tightly coupled memory): the old `lma < 0x20000000` took it from the image
        read = self.reader(
            [(".dtcm", self.ALLOC | self.WRITE, 0x00000400, 0x00000400, b"live")])
        self.assertIsNone(read(0x00000400, 4))

    def test_read_only_section_above_0x20000000_comes_from_the_image(self):
        # flash at a high address: the old check sent it to the board
        read = self.reader(
            [("__llvm_prf_names", self.ALLOC, 0x30000000, 0x30000000, b"names")])
        self.assertEqual(read(0x30000000, 5), b"names")

    def test_read_only_code_copied_to_ram_is_read_live(self):
        read = self.reader(
            [(".ramfunc", self.ALLOC, 0x20000000, 0x10003000, b"code")])
        self.assertIsNone(read(0x20000000, 4))

    def test_a_piece_past_the_section_end_is_read_live(self):
        read = self.reader(
            [("__llvm_prf_data", self.ALLOC, 0x10001000, 0x10001000, b"RECORDS!")])
        self.assertIsNone(read(0x10001004, 8))


class PrinterOnly(unittest.TestCase):
    """kvasir_bench never opens a probe itself: no J-Link tool, GDB server or J-Link DLL anywhere
    in it - every command goes through the printer that holds the probe."""

    def test_no_jlink_tool_or_library_is_named(self):
        files = [HERE / "kvasir_bench.py", *
                 sorted((HERE / "kvasir_bench_lib").glob("*.py"))]
        self.assertGreater(
            len(files), 10, "the entry and every module of the package")
        for path in files:
            code = "\n".join(l for l in path.read_text(
            ).splitlines() if not l.lstrip().startswith("#"))
            for forbidden in ("JLinkExe", "JLinkGDBServer", "JLinkRTT", "libjlinkarm", "pylink",
                              "ctypes", "-CommandFile"):
                self.assertNotIn(
                    forbidden, code, f"{path.name} names {forbidden}")

    def test_probes_come_from_sysfs(self):
        with tempfile.TemporaryDirectory() as d:
            for name, vendor, serial, product in (("3-1", "1366", "000012345678", "J-Link_Bench One"),
                                                  ("3-2", "1366",
                                                   "000087654321", "J-Link"),
                                                  ("1-4", "046d", "x", "Mouse")):
                dev = Path(d) / name
                dev.mkdir()
                (dev / "idVendor").write_text(vendor + "\n")
                (dev / "serial").write_text(serial + "\n")
                (dev / "product").write_text(product + "\n")
            self.assertEqual(printer.probes_on_usb(Path(d)),
                             [("12345678", "J-Link Bench One", "Bench One"), ("87654321", "J-Link", "")])


class HealthRecords(unittest.TestCase):
    """crash's view of Health's KHLT/KHRV and the boot guard's KBTG records, from the printer's answers (uc_log's
    fixture target, health_* cases); the check names from the image's strings."""
    RESIDENT = [
        (".text", 0x1000_0000, b"\x00\x01tick\x00engine\x00core1\x00\xffxled\x00")]

    def lines(self, case):
        return records.health_lines(fixture_answer(case), self.RESIDENT)

    def test_fnv1a_is_the_header_s(self):
        # the FNV-1a reference values; HealthRecords.hpp's loop is the same offset basis and prime
        self.assertEqual(records.fnv1a(b""), 0x811C9DC5)
        self.assertEqual(records.fnv1a(b"a"), 0xE40C292C)
        self.assertEqual(records.fnv1a(b"foobar"), 0xBF9CF968)
        header = (HERE.parent / "src/kvasir/Health/HealthRecords.hpp").read_text()
        self.assertIn("0x811C'9DC5U", header)
        self.assertIn("0x0100'0193U", header)

    def test_names_whole_strings_and_merged_tails(self):
        wanted = {records.fnv1a(b"engine"), records.fnv1a(
            b"led"), records.fnv1a(b"nowhere")}
        self.assertEqual(records.names_by_hash(self.RESIDENT, wanted),
                         {records.fnv1a(b"engine"): "engine", records.fnv1a(b"led"): "led"})

    def test_a_starvation(self):
        out = self.lines("health_a_starvation")
        self.assertIn(
            "check 'engine' (#1) starved, silent 812 ms of the 500 ms allowed, 4321 ms after boot", out[0])
        self.assertIn("0x6", out[0])
        self.assertIn("lastRecovery) is empty", out[1])

    def test_a_reset_inside_on_starved_names_the_check_and_the_attempt(self):
        out = "\n".join(self.lines("health_a_reset_inside_on_starved"))
        self.assertIn(
            "2 recoveries this run, the last check 'core1' (#3) at 9000 ms", out)
        self.assertIn(
            "check 'core1' (#3)'s onStarved was running, attempt 2", out)
        self.assertIn("boot 7, 1 failed run(s) in a row, 4 in all, the last failure starvation "
                      "(check 'core1' (#3)); runOpen healthyThisRun", out)

    def test_an_index_without_a_hash_and_a_hash_not_in_the_image(self):
        out = "\n".join(self.lines("health_an_index_without_a_hash"))
        self.assertIn("check #0 (name hash", out)
        self.assertIn("no such name in this image", out)
        self.assertIn("check #5's onStarved was running, attempt 1", out)
        self.assertIn(
            "escalated to the policy after 1 recovery attempt(s)", out)

    def test_an_external_reset_in_the_guard(self):
        self.assertIn("3 failed run(s) in a row, 5 in all, the last failure external (the reset pin, "
                      "an external watchdog); runOpen", "\n".join(self.lines("health_an_external_reset")))

    def test_a_panic_in_the_guard_and_no_records_at_all(self):
        self.assertIn("the last failure panic (stack smash)",
                      "\n".join(self.lines("health_a_panic_in_the_guard")))
        self.assertEqual(self.lines("records_crash_health_no_symbols"), [])


def parser_shape(parser: argparse.ArgumentParser, path: str = "") -> dict:
    """The parser's structure as data, per subcommand path: every action's option strings, dest, nargs, default,
    const, type, choices, required, help and metavar, in declaration order - not its help text, which COLUMNS and
    Python's coloured help change."""
    out = {}
    actions = []
    for a in parser._actions:
        if isinstance(a, argparse._SubParsersAction):
            for name, sub in a.choices.items():
                out.update(parser_shape(sub, f"{path} {name}".strip()))
            actions.append({"subcommands": sorted(a.choices),
                           "dest": a.dest, "required": a.required})
            continue
        actions.append({"kind": type(a).__name__, "option_strings": a.option_strings, "dest": a.dest,
                        "nargs": a.nargs, "default": a.default, "const": a.const,
                        "type": getattr(a.type, "__name__", a.type), "choices": list(a.choices) if a.choices else None,
                        "required": a.required, "help": a.help, "metavar": a.metavar})
    out[path] = actions
    return out


class CliShape(unittest.TestCase):
    """The command line every session, script and skill types: pinned as data (test_kvasir_bench_cli.json, written
    from the hand-written parser before the registry replaced it). --write-golden writes it anew -
    only for a change of the command line that is meant."""
    GOLDEN = HERE / "test_kvasir_bench_cli.json"

    def test_the_parser_is_the_golden_one(self):
        shape = json.loads(json.dumps(
            parser_shape(kb.build_parser()), sort_keys=True))
        if OPTIONS.write_golden:
            # as `jq .` writes it (the formatter runs it over every *.json): two spaces
            self.GOLDEN.write_text(json.dumps(
                shape, indent=2, sort_keys=True) + "\n")
        golden = json.loads(self.GOLDEN.read_text())
        self.assertEqual(len(
            golden), 27, "the top level, 23 commands, printer and its start / stop / status")
        for path in sorted(set(golden) | set(shape)):
            self.assertEqual(shape.get(path), golden.get(path), f"`{path}`")


class ImageOnce(unittest.TestCase):
    """Each nm run happens at most once per image, however often a command asks; the demangled table is never
    built for the function table (profile)."""
    NM = ("10000100 00000010 T Kvasir::Panic::raise(Kvasir::Panic::Cause)\n"
          "20000000 00000008 B Kvasir::Ubsan::ubsanReports\n"
          "20000010 00000004 D Kvasir::Fault::lastFault\n"
          "20000400 b _LINKER_stack_start_\n"
          "20001400 B _LINKER_stack_end_\n")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.elf = pathlib.Path(directory.name, "t.elf")
        self.elf.write_bytes(tiny_elf(
            [(".text", 0x6, 0x10000000, 0x10000000, bytes(0x110)),
             (".data", 0x3, 0x20000000, 0x10000110, bytes(0x14))],
            [("raise", 0x10000100, 0x10, STT_FUNC, 0), ("reports", 0x20000000, 8, STT_OBJECT, 1),
             ("fault", 0x20000010, 4, STT_OBJECT, 1)]))

    def image(self, asked):
        return image.Image(self.elf, run_nm=lambda elf, demangle: asked.append(demangle) or self.NM)

    def test_one_demangled_run_for_every_lookup(self):
        asked = []
        img = self.image(asked)
        for _ in range(4):   # crash asked four times
            self.assertEqual(img.exact("Kvasir::Ubsan::ubsanReports"),
                             (0x20000000, 8, "Kvasir::Ubsan::ubsanReports"))
        self.assertIsNone(img.exact("Kvasir::Ubsan"), "exact is exact")
        self.assertEqual(img.one("lastFault$").address, 0x20000010)
        self.assertEqual(img.any_exact(
            "_LINKER_stack_start_").address, 0x20000400, "no size, any type")
        self.assertEqual(img.any_exact(
            "Kvasir::Panic::raise(Kvasir::Panic::Cause)", "tTwW").address, 0x10000100)
        self.assertIsNone(img.any_exact(
            "Kvasir::Ubsan::ubsanReports", "tTwW"), "of the types asked for")
        self.assertEqual(asked, [True])
        self.assertEqual([s.name for s in img.objects], [
                         "Kvasir::Ubsan::ubsanReports", "Kvasir::Fault::lastFault"])

    def test_the_function_table_reads_only_the_mangled_table(self):
        asked = []
        img = self.image(asked)
        self.assertEqual(img.functions, img.functions)
        self.assertEqual(asked, [False])

    def test_code_ranges_from_the_sections(self):
        # SHF_ALLOC | SHF_EXECINSTR at the run address: a RAM function's section counts where it runs
        with tempfile.TemporaryDirectory() as d:
            elf = pathlib.Path(d, "t.elf")
            elf.write_bytes(tiny_elf([(".text", 0x6, 0x10000000, 0x10000000, b"code"),
                                      (".data", 0x3, 0x20000000,
                                       0x10000004, b"data"),
                                      (".ramfunc", 0x6, 0x20000100, 0x10000008, b"fast")]))
            img = image.Image(elf)
            self.assertEqual(img.code_ranges, [
                             (0x10000000, 0x10000004), (0x20000100, 0x20000104)])
            self.assertTrue(img.is_code(0x10000003))
            self.assertFalse(img.is_code(0x20000000))
            self.assertTrue(img.is_code(0x20000101), "a Thumb address")


class DataObjects(unittest.TestCase):
    """What peek and poke find by name: the ELF's symbols of type OBJECT that the target holds, whatever letter nm
    gives them. .data lies in an executable section where the RAM functions live with it, and nm calls its variables
    `t` there: the RTT block, the announced reset, the health state were "matches 0 objects"."""
    NM = ("10000100 00000010 T fast()\n"
          "10000120 00000008 T App::table\n"
          "20000000 00000010 t kvasir_announced_reset\n"
          "20000010 00000008 t App::fromRam()\n"
          "20000100 00000004 b App::counter\n"
          "20000400 00000000 B _LINKER_stack_start_\n"
          "00000000 00000001 d remote_fmt_cfg_USE_CATALOG_1_\n")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        elf = pathlib.Path(directory.name, "t.elf")
        # .data: written, and executable for the RAM function in it; .catalog: only in the file, never on the target
        elf.write_bytes(tiny_elf(
            [(".text", 0x6, 0x10000000, 0x10000000, bytes(0x128)),
             (".data", 0x7, 0x20000000, 0x10000128, bytes(0x18)),
             (".bss", 0x3, 0x20000100, 0x20000100, bytes(4)),
             (".catalog", 0x0, 0, 0, b"x")],
            [("_Z4fastv", 0x10000100, 0x10, STT_FUNC, 0), ("_ZN3App5tableE", 0x10000120, 8, STT_OBJECT, 0),
             ("kvasir_announced_reset", 0x20000000, 16, STT_OBJECT, 1),
             ("_ZN3App7fromRamEv", 0x20000010, 8, STT_FUNC, 1),
             ("_ZN3App7counterE", 0x20000100, 4, STT_OBJECT, 2),
             ("_LINKER_stack_start_", 0x20000400, 0, 0, 2),
             ("_catalog", 0, 1, STT_OBJECT, 3)]))
        self.image = image.Image(elf, run_nm=lambda _elf, _demangle: self.NM)

    def test_a_variable_with_a_start_value_is_found(self):
        self.assertEqual(self.image.one("announced_reset"),
                         (0x20000000, 16, "kvasir_announced_reset"))
        self.assertEqual(self.image.exact(
            "App::table"), (0x10000120, 8, "App::table"), "a constant beside the code")

    def test_functions_labels_and_what_only_the_file_holds_are_no_objects(self):
        self.assertEqual([s.name for s in self.image.objects],
                         ["App::table", "kvasir_announced_reset", "App::counter"])


class PeekPrinter(unittest.TestCase):
    """peek against a fake printer that answers every read from a little memory."""
    MEMORY = {0x20000100: b"\x2a\x00\x00\x00", 0x40000000: bytes.fromhex("27 49 00 20"),
              0x40028000: bytes(range(40)), 0x20000200: bytes(12)}

    def peek(self, *words):
        """(exit code, output, errors, the pieces read, whether the build was checked)"""
        asked, checked = [], []

        class Asked:
            def __init__(self, *_):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def ask(self, req):
                pieces = [(p["address"], p["size"]) for p in req["pieces"]]
                asked.append(pieces)
                return {"cmd": "read", "unix_us": 5, "data": [PeekPrinter.MEMORY[a][:n].hex() for a, n in pieces]}
        cmd = next(c for c in session.REGISTRY if c.path == ("peek",))
        objects = [image.Symbol(0x20000100, 4, "App::counter"), image.Symbol(
            0x20000200, 12, "App::state")]
        with tempfile.TemporaryDirectory() as b:
            Path(b, "CMakeCache.txt").write_text("")
            Path(b, "t.elf").write_text("")
            Path(b, "t.printer_args").write_text("--device\nD\n")
            args = kb.build_parser().parse_args(["peek", b, "t", *words])
            with unittest.mock.patch.object(printer, "need_printer", return_value=Path(b, "sock")), \
                    unittest.mock.patch.object(printer, "check_build",
                                               side_effect=lambda *_: checked.append(True)), \
                    unittest.mock.patch.object(image.Image, "objects", objects), \
                    unittest.mock.patch.object(commands, "Connection", Asked), \
                    unittest.mock.patch.object(gdb_stub, "decode_typed",
                                               side_effect=lambda _t, jobs: ["{decoded}"] * len(jobs)), \
                    unittest.mock.patch.object(commands, "request", side_effect=lambda _c, req, **_: asked.append(req) or {
                        "hit": True, "first": 0, "last": 1, "waited_us": 1500, "unix_us": 7}), \
                    contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                try:
                    session.run(cmd, args)
                    code = 0
                except SystemExit as e:
                    code = e.code
        return code, out.getvalue(), err.getvalue(), asked, bool(checked)

    def test_an_address_with_a_length_needs_no_build(self):
        code, out, err, asked, checked = self.peek("0x4000_0000:4")
        self.assertEqual((code, asked, checked),
                         (0, [[(0x40000000, 4)]], False), err)
        self.assertIn("0x40000000:4 = 536889639 (0x20004927)", out)

    def test_a_block_is_shown_as_words_by_address(self):
        code, out, err, asked, _ = self.peek("0x40028000:0x24")
        self.assertEqual((code, asked), (0, [[(0x40028000, 36)]]), err)
        self.assertEqual([l.split() for l in out.splitlines()[1:4]],
                         [["0x40028000", "03020100", "07060504", "0b0a0908", "0f0e0d0c"],
                          ["0x40028010", "13121110", "17161514",
                              "1b1a1918", "1f1e1d1c"],
                          ["0x40028020", "23222120"]])

    def test_an_address_beside_a_symbol_checks_the_build_for_the_symbol(self):
        code, out, err, asked, checked = self.peek(
            "App::counter", "0x40000000:4")
        self.assertEqual((code, asked, checked), (0, [
                         [(0x20000100, 4), (0x40000000, 4)]], True), err)
        self.assertIn("App::counter = 42 (0x2a)", out)
        # a struct is decoded by itself, the address beside it stays a number
        code, out, err, _, _ = self.peek("App::state", "0x40000000:4")
        self.assertEqual(code, 0, err)
        self.assertIn("App::state = {decoded}", out)
        self.assertIn("0x40000000:4 = 536889639", out)

    def test_until_watches_an_address(self):
        code, out, err, asked, checked = self.peek(
            "0x40000000:4", "--until", "== 1")
        self.assertEqual((code, checked), (0, False), err)
        self.assertEqual(asked[0]["piece"], {"address": 0x40000000, "size": 4})
        self.assertIn("0x40000000:4: 0 -> 1", out)

    def test_what_an_address_needs_is_said(self):
        for words, text in ((("0x40000000",), "an address needs a length: 0x40000000:4"),
                            (("0x40000000:0",), "1 to 4096 bytes"), ((
                                "0x40000000:5000",), "1 to 4096 bytes"),
                            (("0x40000000:four",), "1 to 4096 bytes"),
                            (("0x1_0000_0000:4",), "past the 32-bit address space"),
                            (("0xFFFFFFFE:4",), "past the 32-bit address space"),
                            (("0x40000000:4", "--typed"), "--typed decodes a symbol by the ELF's debug info; "
                             "0x40000000:4 is an address")):
            code, _, err, asked, _ = self.peek(*words)
            self.assertEqual((code, asked), (1, []), words)
            self.assertIn(text, err)


class SessionLazy(unittest.TestCase):
    """A Session asks for the printer when a command first needs it, and once."""

    def test_no_printer_until_asked_and_then_once(self):
        with unittest.mock.patch.object(printer, "need_printer", return_value=pathlib.Path("sock")) as need:
            s = session.Session(types.SimpleNamespace(
                build="b", target="t"), "the peek")
            need.assert_not_called()
            self.assertEqual(s.control, pathlib.Path("sock"))
            self.assertEqual(s.control, pathlib.Path("sock"))
            need.assert_called_once_with(s.tree, "the peek", False)

    def test_the_build_check_finds_the_printer_for_the_firmware_check(self):
        with unittest.mock.patch.object(printer, "need_printer", return_value=pathlib.Path("sock")) as need, \
                unittest.mock.patch.object(printer, "check_build") as check:
            s = session.Session(types.SimpleNamespace(
                build="b", target="t"), "the UB counter")
            s.check_build(True)
            self.assertEqual(s.control, pathlib.Path("sock"))
            need.assert_called_once_with(s.tree, "the firmware check", False)
            check.assert_called_once_with(s.tree, pathlib.Path("sock"), True)

    def test_guards_in_order_before_the_command(self):
        calls = []
        cmd = session.Command(("x",), lambda s, a: calls.append(
            "run"), [], True, "x", "reset", True)
        with unittest.mock.patch.object(trees, "Tree", return_value=types.SimpleNamespace(log_dir=Path("/nonexistent"))), \
                unittest.mock.patch.object(session.Session, "check_owner", lambda s: calls.append(("owner", s.take_over))), \
                unittest.mock.patch.object(session.Session, "confirm", lambda s, a, c: calls.append(("confirm", a, c))), \
                unittest.mock.patch.object(session.Session, "check_build", lambda s, ok: calls.append(("build", ok))):
            session.run(cmd, types.SimpleNamespace(
                build="b", target="t", debug_probe=None, confirm=True, stale_ok=False, take_over=True,
                jlink=None, printer_bin=None))
        self.assertEqual(
            calls, [("owner", True), ("confirm", "reset", True), ("build", False), "run"])


class SnapshotRelease(unittest.TestCase):
    """snapshot halts, reads the registers and lets the core go on the session's one connection; when anything in
    between fails, `go` is still sent - on a connection of its own, the session's may be the one that broke."""

    def run_snapshot(self, gdb_error=None):
        asked, separate = [], []

        def ask(_s, req, timeout=None):
            asked.append(req["cmd"])
            return {"halt": {"halted": True}, "registers": {"values": list(range(20))}}.get(req["cmd"], {})

        @contextlib.contextmanager
        def stub(control, registers):
            self.assertEqual(registers, list(range(17)))
            yield 1234

        def run_gdb_script(*_):
            if gdb_error:
                raise gdb_error
        with unittest.mock.patch.object(session.Session, "ask", ask), \
                unittest.mock.patch.object(gdb_stub, "printer_gdb_stub", stub), \
                unittest.mock.patch.object(gdb_stub, "run_gdb_script", run_gdb_script), \
                unittest.mock.patch.object(commands, "request", lambda c, r, **_: separate.append(r["cmd"]) or {}), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                commands.snapshot(fake_session(control=Path(
                    "sock")), types.SimpleNamespace(var=[], frames=5))
            except RuntimeError:
                pass
        return asked, separate

    def test_one_connection(self):
        self.assertEqual(self.run_snapshot(),
                         (["halt", "registers", "go"], []))

    def test_go_after_a_failed_gdb_run(self):
        self.assertEqual(self.run_snapshot(RuntimeError(
            "gdb timed out")), (["halt", "registers"], ["go"]))


class PluginContract(unittest.TestCase):
    """A chip plugin's `run(bench, args)` gets the Session: bench.read([a]) -> (stamp, [word]), bench.write([(a, v)])
    -> [word read back], on one connection to the printer."""

    def test_read_and_write_words(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "control.sock"
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(path))
            server.listen(1)
            asked = []

            def printer_side():
                conn, _ = server.accept()
                with conn, conn.makefile("rw") as f:
                    for line in f:
                        req = json.loads(line)
                        asked.append(req)
                        word = (0x12345678).to_bytes(4, "little").hex()
                        f.write(json.dumps({"cmd": req["cmd"], "unix_us": 77,
                                            "data": [word] * len(req.get("pieces") or req.get("words"))}) + "\n")
                        f.flush()

            thread = threading.Thread(target=printer_side, daemon=True)
            thread.start()
            with fake_session(control=path) as bench:
                self.assertEqual(bench.read([0x40000000]), (77, [0x12345678]))
                self.assertEqual(bench.write([(0x40000004, 5)]), [0x12345678])
            thread.join(timeout=5)
            server.close()
            self.assertEqual([r["cmd"] for r in asked], ["read", "write"])


class CrashOutput(unittest.TestCase):
    """`crash` on a halt: the register lines, the stack's code words, the records, then this run's COREFAULT line -
    from the printer's history directly (it ran `kvasir_bench.py log` as a second process before), the same text."""
    HALT = ("core halted: exception=3 pc=0x10000124 lr=0x10000201 sp=0x20001fd0 xpsr=0x61000003 "
            "stack: 20001000 10000201 00000007 10000125")

    def run_crash(self, history_lines, history_error=None, halt_kind="halt"):
        tree = types.SimpleNamespace(build="b", target="t")
        s = fake_session(tree, control=pathlib.Path("sock"))
        s.tree.image = types.SimpleNamespace(
            is_code=lambda a: 0x10000000 <= (a & ~1) < 0x10001000)
        s.records = lambda kinds: fixture_answer("records_crash")
        asked = []

        def history(control, **filters):
            asked.append(filters)
            if history_error:
                raise history_error
            return history_lines, {"cmd": "backlog_end"}
        out = io.StringIO()
        with unittest.mock.patch.object(commands, "request", return_value={"messages": [
            {"level": "info", "text": "core running", "time": "12:00:00.000"},
            {"level": "error", "text": self.HALT, "time": "12:00:01.500"} | (
                {"kind": halt_kind} if halt_kind else {})]}), \
                unittest.mock.patch.object(commands, "addr2line", lambda tree, addrs: {
                    a: f"fn_{a:x}()  src/x.cpp:{a & 0xff}" for a in addrs}), \
                unittest.mock.patch.object(records, "full_records", lambda s, answer: print("[records]")), \
                unittest.mock.patch.object(records, "print_health_records", lambda s, answer: print("[health]")), \
                unittest.mock.patch.object(commands, "history", history), \
                unittest.mock.patch.object(printer, "mark_seq", return_value=41), \
                contextlib.redirect_stdout(out):
            commands.crash(s, types.SimpleNamespace())
        return out.getvalue(), asked

    def event(self, ms, message):
        return {"uc_time_ns": int(ms * 1e6), "level": "crit", "module": "", "file": "f.cpp", "line": 3,
                "message": message}

    def test_the_text(self):
        fault = self.event(10, "COREFAULT " + "x" * 700)
        text, asked = self.run_crash(
            [self.event(5, "COREFAULT older"), self.event(9, "other"), fault])
        lines = text.splitlines()
        self.assertEqual(lines[:9], [
            "core halted at 12:00:01.500 in HardFault",
            "  pc    0x10000124  fn_10000124()  src/x.cpp:36",
            "  lr    0x10000201  fn_10000200()  src/x.cpp:0",
            "  sp    0x20001fd0",
            "  xpsr  0x61000003",
            "  words on the stack that point into code (return addresses, the stacked pc/lr - "
            "Kvasir's fault handler moves sp, so the faulting frame is in its own log line):",
            "    sp+4   0x10000201  fn_10000200()  src/x.cpp:0",
            "    sp+12  0x10000125  fn_10000124()  src/x.cpp:36",
            "[records]"])
        self.assertEqual(lines[9], "[health]")
        self.assertEqual(len(lines), 11, "the last COREFAULT line only")
        # what `log --grep COREFAULT --since-mark --last 1 --width 600` printed, stripped
        self.assertEqual(lines[10], "  log: " +
                         uc_log_client.log_line_text(fault)[:600].strip())
        self.assertEqual(asked, [{"min_level": None, "modules": None, "not_modules": None, "since_seq": 41}],
                         "since this tool's last mark, filtered here")

    def test_the_exception_names_come_from_the_printer(self):
        """0-15 by the answer's exception_names (the "IRQ -N" text of 1, 7, 12 is gone), 16 and up as IRQ n - 16."""
        for exception, name in ((0, "thread mode (a breakpoint or a debugger halted it)"), (1, "exception 1"),
                                (7, "SecureFault"), (12, "DebugMonitor"), (15, "SysTick"), (20, "IRQ 4")):
            with self.subTest(exception=exception):
                self.HALT = f"core halted: exception={exception} pc=0x10000124 lr=0x10000201"
                text, _ = self.run_crash([])
                self.assertEqual(text.splitlines()[
                                 0], f"core halted at 12:00:01.500 in {name}")

    def test_a_record_that_could_not_be_read_stops_it(self):
        """A failed read is no empty record: before the printer decoded them a refused read died, and still does."""
        for halt in (True, False):
            with self.subTest(halt=halt):
                s = fake_session(control=pathlib.Path("sock"))
                s.tree.image = types.SimpleNamespace(is_code=lambda a: False)
                s.records = lambda kinds: {"fault": {"address": 0x20000000, "valid": False, "error": "probe gone"},
                                           "panic_causes": [], "exception_names": ["thread mode"] * 16}
                messages = [{"level": "error", "text": self.HALT, "time": "12:00:01.500", "kind": "halt"}] if halt \
                    else []
                err, out = io.StringIO(), io.StringIO()
                with unittest.mock.patch.object(commands, "request", return_value={"messages": messages}), \
                        unittest.mock.patch.object(commands, "addr2line", return_value={}), \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                        self.assertRaises(SystemExit) as exit_:
                    commands.crash(s, types.SimpleNamespace())
                self.assertEqual(exit_.exception.code, 1)
                self.assertEqual(err.getvalue(), "kvasir_bench: the fault record at 0x20000000 could not be read "
                                                 "through the printer: probe gone\n")
                # the halt's own lines come from the printer's message, not from a read: they are still printed
                self.assertEqual(
                    "core halted at 12:00:01.500 in thread mode" in out.getvalue(), halt)

    def test_a_plain_error_with_the_words_is_no_halt(self):
        text, _ = self.run_crash([], halt_kind=None)
        self.assertEqual(
            text, "no 'core halted' message: the printer did not see the core stop\n[records]\n[health]\n")

    def test_an_unreadable_history_ends_after_the_records(self):
        from uc_log_client import ControlError
        text, _ = self.run_crash(
            [], history_error=ControlError("unknown command"))
        self.assertTrue(text.endswith("[records]\n[health]\n"), text)


class ChunkedReads(unittest.TestCase):
    """Session.read_bytes: every request as large as the printer takes (READ_BYTES), all on the session's one
    connection; the gdb stub's reads answer None for a refused one."""

    def test_one_connection_largest_requests(self):
        asked = []

        def ask(req):
            asked.append(req["pieces"])
            (address, size), = [(p[0], p[1]) if isinstance(p, list) else (p["address"], p["size"])
                                for p in req["pieces"]]
            return {"cmd": "read", "unix_us": 1, "data": [bytes(size).hex()]}
        s = fake_session(control=pathlib.Path("sock"))
        with unittest.mock.patch.object(session.Session, "ask", lambda self, req: ask(req)):
            self.assertEqual(len(s.read_bytes(0x20000000, 2 * uc_log_client.READ_BYTES + 10)),
                             2 * uc_log_client.READ_BYTES + 10)
        self.assertEqual(len(asked), 3)

    def test_a_refused_read_is_none_for_the_stub(self):
        from uc_log_client import ControlError

        def ask(req):
            raise ControlError("not readable")
        self.assertIsNone(printer.read_chunked(ask, 0, 8, on_error="none"))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            printer.read_chunked(ask, 0, 8)


class ToolLookup(unittest.TestCase):
    def test_llvm_first_then_gnu_then_plain_and_none_is_said(self):
        for present, want in ((["llvm-nm", "arm-none-eabi-nm", "nm"], "/bin/llvm-nm"),
                              (["arm-none-eabi-nm", "nm"], "/bin/arm-none-eabi-nm"), (["nm"], "/bin/nm")):
            with unittest.mock.patch.object(shutil, "which", lambda n: f"/bin/{n}" if n in present else None):
                self.assertEqual(image.tool("nm"), want)
        err = io.StringIO()
        with unittest.mock.patch.object(shutil, "which", return_value=None), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit):
            image.tool("addr2line")
        self.assertIn(
            "no llvm-addr2line / arm-none-eabi-addr2line / addr2line in PATH", err.getvalue())


class ChipStartsAPrinter(unittest.TestCase):
    """A chip command with no printer running starts one, as every command does (and it stops at the end)."""

    def test_the_plugin_gets_a_started_printer(self):
        chip = next(c for c in session.REGISTRY if c.path == ("chip",))
        plugin = types.SimpleNamespace(commands=lambda: {"xip": ("x", lambda p: None,
                                                                 lambda bench, a: print(bench.control))})
        with unittest.mock.patch.object(trees, "Tree", return_value=types.SimpleNamespace(
                build="b", target="t", log_dir=Path("/nonexistent"))), \
                unittest.mock.patch.object(commands, "load_chip_plugin", return_value=plugin), \
                unittest.mock.patch.object(printer, "need_printer", return_value=pathlib.Path("sock")) as need, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            session.run(chip, types.SimpleNamespace(
                build="b", target="t", debug_probe=None, jlink=None, printer_bin=None, rest=["xip"]))
        need.assert_called_once_with(
            unittest.mock.ANY, "the chip command", False)
        self.assertEqual(out.getvalue(), "sock\n")


class RecordConstantsPinned(unittest.TestCase):
    """The host copies of what the firmware writes for a debugger that the printer does not decode (coverage), held to
    the SDK's sources, and the build id held to the printer's firmware check."""
    SRC = HERE.parent / "src" / "kvasir"

    def constant(self, header, pattern):
        match = re.search(pattern, (self.SRC / header).read_text())
        self.assertIsNotNone(match, f"{pattern} in {header}")
        return int(match.group(1).replace("'", ""), 0)

    def test_coverage_manifest(self):
        self.assertEqual(coverage_data.COVERAGE_MAGIC,
                         self.constant("Util/Coverage.hpp", r"constexpr\s+std::uint32_t\s+magicValue\s*=\s*([0-9xA-Fa-f']+)U"))
        self.assertEqual(coverage_data.COVERAGE_PIECES, self.constant(
            "Util/Coverage.hpp", r"Piece\s+pieces\[(\d+)\]"))

    def test_hex_build_id_is_the_printers(self):
        """uc_log tests/hex_image_tests.cpp's fixture: its imageCrc there is the same literal"""
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "t_flash.hex").write_text(
                ":020000041000EA\n:0400000001020304F2\n:0400040005060708DE\r\n:020000042000DA\n:02000000AABB99\n"
                ":0400000510000101E5\n:00000001FF\n")
            self.assertEqual(trees.hex_build_id(
                types.SimpleNamespace(build=Path(tmp), target="t")), "1c6c3b4b")


class BoardAndTree(unittest.TestCase):
    """check_build: symbols of the tree's ELF are read from a board only where the printer says that it runs the
    tree's build."""

    def check(self, state, board, stale_ok=False, tree="1111aaaa"):
        answer = {"firmware": {"state": state,
                               "build": None if board is None else int(board, 16)}}
        with unittest.mock.patch.object(printer, "request", lambda *_: answer), \
                unittest.mock.patch.object(printer, "hex_build_id", lambda _tree: tree), \
                contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(err):
            printer.check_build(types.SimpleNamespace(
                target="fw"), Path("control.sock"), stale_ok)
        return err.getvalue()

    def refused(self, state, board):
        with self.assertRaises(SystemExit) as refusal:
            self.check(state, board)
        self.assertEqual(refusal.exception.code, 4)

    def test_the_trees_build_runs(self):
        self.assertEqual(self.check("match", "1111aaaa"), "")

    def test_another_image_refused(self):
        self.refused("different", "2222bbbb")

    def test_rebuilt_since_refused(self):
        self.refused("match", "2222bbbb")

    def test_the_kept_build_refused(self):
        """The printer decodes with the files it kept of the build before the tree's; the tree's symbols are not
        that build's."""
        self.refused("earlier", "2222bbbb")
        self.assertIn("rebuilt since the board was flashed",
                      self.check("earlier", "2222bbbb", stale_ok=True))

    def test_the_kept_build_built_again(self):
        self.assertEqual(self.check("earlier", "1111aaaa"), "")

    def test_unchecked_is_said(self):
        """Nothing is known against the tree: the printer has not looked yet, or it is the tree's build it could not
        check."""
        for board in (None, "1111aaaa"):
            with self.subTest(board=board):
                self.assertIn("could not check",
                              self.check("unchecked", board))

    def test_unchecked_with_another_build_refused(self):
        """The printer could not read the target, and the build whose files it goes on with is not the tree's."""
        self.refused("unchecked", "2222bbbb")
        said = self.check("unchecked", "2222bbbb", stale_ok=True)
        self.assertIn("could not check", said)
        self.assertIn("2222bbbb", said)


class FixtureTarget:
    """uc_log's fixture target (tests/data/records) as a command sees a board: the image (code where fixture.json
    says, its resident bytes = its flash regions, for addr2line and the check names) and the printer that answers a
    records request with the fixture case's answer (records_fixture.jsonl)."""

    def __init__(self):
        fixture = json.loads((FIXTURE / "fixture.json").read_text())
        code = (fixture["code"]["start"], fixture["code"]["end"])
        flash = [(".rodata", m["address"], bytes.fromhex(m["hex"])) for m in fixture["memory"]
                 if m["address"] < 0x20000000]
        self.image = types.SimpleNamespace(is_code=lambda address: code[0] <= (address & ~1) < code[1],
                                           resident=lambda: flash)

    def session(self, case: str):
        return types.SimpleNamespace(tree=types.SimpleNamespace(build="b", target="t"), image=self.image,
                                     control=pathlib.Path("sock"), records=lambda kinds: fixture_answer(case))


def run_text(fn) -> dict:
    """What a command prints: stdout and stderr lines, its exit code."""
    out, err, code = io.StringIO(), io.StringIO(), 0

    def fake_addr2line(_tree, addresses):
        return {a: f"fn_{a:08x}()  src/fixture.cpp:{a & 0xff}" for a in addresses}
    with unittest.mock.patch.object(records, "addr2line", fake_addr2line), \
            unittest.mock.patch.object(commands, "addr2line", fake_addr2line), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            fn()
        except SystemExit as e:
            code = e.code
    return {"stdout": out.getvalue().splitlines(), "stderr": err.getvalue().splitlines(), "exit": code}


class RecordTextGoldens(unittest.TestCase):
    """The text of crash's records, stack, ub, trace and panic's requests over uc_log's fixture target, written from
    the per-record Python decoders before the printer became the one decoder (step 149 LG6 P0): the same text must
    come out of the `records` / `raise_panic` answers. test_kvasir_bench_records.json; --write-golden
    writes it anew - only for a text change that is meant."""
    GOLDEN = HERE / "test_kvasir_bench_records.json"

    @staticmethod
    def crash_records(case):
        s = FixtureTarget().session(case)
        answer = fixture_answer(case)
        return run_text(lambda: (records.full_records(s, answer), records.print_health_records(s, answer)))

    @staticmethod
    def command(which, case, **options):
        fn = {"stack": commands.stack, "ub": commands.ub,
              "trace": commands.trace}[which]
        args = types.SimpleNamespace(stale_ok=False, **options)
        return run_text(lambda: fn(FixtureTarget().session(case), args))

    @staticmethod
    def trace(case, name=None, last=0, hex=False, delta=False):
        return RecordTextGoldens.command("trace", case, name=name, last=last, hex=hex, delta=delta)

    @staticmethod
    def panic(cause):
        sent = []
        s = fake_session(control=pathlib.Path("sock"))
        s.ask = lambda req, timeout=None: sent.append(
            req) or {"cmd": "raise_panic"}
        with unittest.mock.patch.object(printer, "set_mark", lambda *_: None):
            text = run_text(lambda: commands.panic(
                s, types.SimpleNamespace(cause=cause)))
        return text | {"requests": sent}

    def cases(self) -> dict:
        return {
            "crash_records": self.crash_records("records_lld"),
            "crash_records_empty": self.crash_records("records_crash_health_empty"),
            "crash_records_no_symbols": self.crash_records("records_crash_health_no_symbols"),
            "stack_painted": self.command("stack", "records_lld"),
            "stack_not_painted": self.command("stack", "records_stacks_not_painted"),
            "stack_no_symbols": self.command("stack", "records_stacks_no_symbols"),
            "ub_reports": self.command("ub", "records_lld"),
            "ub_none": self.command("ub", "records_ubsan_none"),
            "ub_not_sanitize": self.command("ub", "records_ubsan_not_sanitize"),
            "trace_isr": self.trace("records_lld", "isr"),
            "trace_edges": self.trace("records_lld", "edges"),
            "trace_last_5": self.trace("records_lld", last=5),
            "trace_edges_delta_last_8": self.trace("records_lld", "edges", last=8, delta=True),
            "trace_edges_hex_last_5": self.trace("records_lld", "edges", last=5, hex=True),
            "trace_written_while_reading": self.trace("records_trace_written_while_reading", "edges", last=6),
            # 6 more while reading: the records 0..2 may be overwritten, they are dropped
            "trace_written_while_reading_drops": self.trace("records_trace_written_while_reading_drops", "isr"),
            "trace_no_ring_of_that_name": self.trace("records_lld", "nope"),
            "trace_no_rings": self.trace("records_trace_no_rings"),
            "trace_a_storage_without_its_descriptor": self.trace("records_trace_a_storage_without_its_descriptor"),
            "panic_check_failed": self.panic("check-failed"),
            "panic_user": self.panic("user"),
        }

    def test_the_text_is_the_golden_one(self):
        cases = json.loads(json.dumps(self.cases()))
        if OPTIONS.write_golden:
            self.GOLDEN.write_text(json.dumps(
                cases, indent=2, sort_keys=True) + "\n")
        golden = json.loads(self.GOLDEN.read_text())
        for name in sorted(set(golden) | set(cases)):
            self.assertEqual(cases.get(name), golden.get(name), name)

    def test_the_fixture_is_what_its_readme_says(self):
        # a few anchors of the fixture, so a regenerated one that drifts is seen here and not only as golden noise
        answer = fixture_answer("records_lld")
        self.assertEqual(answer["panic"]["record"]["cause"], 7)
        self.assertEqual([r["name"]
                         for r in answer["rings"]], ["edges", "isr"])
        self.assertEqual(answer["rings"][0]["count"], 1500)


class StaticBound(unittest.TestCase):
    """`stack` beside the static bound (cmake/tools/stack_bound.py's <target>_stack.json): measured above a bound that
    is not a lower bound is an error (exit 1), above a LOWER BOUND a note; a report older than the ELF is not read."""

    def report(self, bound, lower, core=0):
        return {"cores": [{"core": core, "bound": bound, "lower": lower}]}

    def test_verdicts(self):
        line, error = commands.bound_verdict(
            500, {"bound": 740, "lower": False})
        self.assertEqual(
            line, "static bound 740 B (this ELF), measured 500 B (68 % of it)")
        self.assertFalse(error)
        line, error = commands.bound_verdict(
            800, {"bound": 740, "lower": False})
        self.assertTrue(error)
        self.assertTrue(line.startswith("ERROR static bound 740 B"), line)
        line, error = commands.bound_verdict(
            800, {"bound": 740, "lower": True})
        self.assertFalse(error)
        self.assertIn("LOWER BOUND", line)
        self.assertIn("a path the analysis cannot see ran", line)

    def run_stack(self, report, used, *, stale=False):
        with tempfile.TemporaryDirectory() as d:
            elf = Path(d) / "t.elf"
            elf.write_bytes(b"")
            json_file = Path(d) / "t_stack.json"
            json_file.write_text(json.dumps(report))
            if stale:   # the report from before the last link
                os.utime(json_file, (1, 1))
            stacks = {"stacks": [{"name": "core 0 stack", "valid": True, "low": 0x20000000, "high": 0x20001000,
                                  "size": 4096, "used": used, "never": 4096 - used}]}
            s = types.SimpleNamespace(tree=types.SimpleNamespace(build="b", target="t", elf=elf),
                                      records=lambda kinds: stacks)
            return run_text(lambda: commands.stack(s, types.SimpleNamespace(stale_ok=False)))

    def test_measured_within_the_bound(self):
        out = self.run_stack(self.report(740, False), 432)
        self.assertEqual(out["exit"], 0)
        self.assertEqual(
            out["stdout"][-1], "  core 0: static bound 740 B (this ELF), measured 432 B (58 % of it)")

    def test_measured_above_the_bound_is_an_error(self):
        out = self.run_stack(self.report(400, False), 432)
        self.assertEqual(out["exit"], 1)
        self.assertTrue(
            out["stderr"][-1].startswith("  core 0: ERROR static bound 400 B"), out)

    def test_measured_above_a_lower_bound_is_a_note(self):
        out = self.run_stack(self.report(400, True), 432)
        self.assertEqual(out["exit"], 0)
        self.assertIn("above a lower bound", out["stdout"][-1])

    def test_a_report_older_than_the_elf_is_not_read(self):
        out = self.run_stack(self.report(400, False), 432, stale=True)
        self.assertEqual(out["exit"], 0)
        self.assertIn("no static bound", out["stdout"][-1])


if __name__ == "__main__":
    own = argparse.ArgumentParser(add_help=False)
    own.add_argument("--write-golden", action="store_true")
    own.add_argument("--gdb-elf", type=Path)
    OPTIONS, unittest_s = own.parse_known_args()
    unittest.main(argv=[sys.argv[0], *unittest_s])
