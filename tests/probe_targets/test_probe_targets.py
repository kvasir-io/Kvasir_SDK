#!/usr/bin/env python3
"""cmake/probe.cmake: the targets of a firmware tree whose board is on a Kvasir debug probe. Configures
tests/probe_targets/project (two images through target_add_probe_targets) for each form of KVASIR_DEBUG_PROBE and checks

  - what the form means to the printer (debug_probe_arguments: the keywords of target_add_uc_log_rtt_jlink),
  - debug_probe.args, the tree's chip and probe for reset and connect, byte for byte,
  - the targets themselves, run: flash_<image>, reset and connect are built with a stand-in for uc_log_probe_tool
    that writes down its arguments - the image's own <image>.printer_args for a flash, the tree's for reset and
    connect, through uc_log's uc_log_probe_target.py (no printer serves the tree here, so the tool is run),
  - a value that names no probe, and a tree without uc_log's host tools: the configure stops and says why.

No probe, no printer: needs cmake and a build tool (ninja or make).

    python3 tests/probe_targets/test_probe_targets.py -v
"""

import json
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SDK = HERE.parent.parent
RP_LIKE = ["w4 0x40012004 0x00010000", "w4 0x4005801c 0x00000000"]
GENERATOR = ["-G", "Ninja"] if shutil.which("ninja") else []
CAN_BUILD = bool(shutil.which("ninja") or shutil.which("make"))


@unittest.skipUnless(shutil.which("cmake"), "needs cmake")
class ProbeTargets(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.build = Path(self.tmp.name) / "build"
        self.ran = Path(self.tmp.name) / "tool_ran.json"
        self.tool = Path(self.tmp.name) / "fake_probe_tool"
        self.tool.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                             f"open({str(self.ran)!r}, 'w').write(json.dumps([os.getcwd(), *sys.argv[1:]]))\n")
        self.tool.chmod(self.tool.stat().st_mode | stat.S_IXUSR)

    def cmake(self, probe, **cache):
        args = ["cmake", "-S", str(HERE / "project"), "-B", str(self.build), f"-DKVASIR_SDK_DIR={SDK}",
                f"-DTEST_PYTHON={sys.executable}", f"-DTEST_TOOL={self.tool}", "-DTEST_MPU=TEST_DEVICE",
                f"-DTEST_DEBUG_PROBE={probe}", *GENERATOR]
        args += [f"-D{k}={v}" for (k, v) in cache.items()]
        return subprocess.run(args, capture_output=True, text=True)

    def configure(self, probe, **cache):
        result = self.cmake(probe, **cache)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("CMake Warning", result.stderr)

    def tree_args(self):
        return (self.build / "debug_probe.args").read_text()

    def arguments(self):
        return (self.build / "arguments.txt").read_text()

    def run_target(self, target):
        """What the stand-in tool was run with by `target`: [its working directory, arguments...]."""
        self.ran.unlink(missing_ok=True)
        result = subprocess.run(["cmake", "--build", str(self.build), "--target", target],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.ran.exists(
        ), f"{target} did not run the tool:\n{result.stdout}{result.stderr}")
        return json.loads(self.ran.read_text())

    def check_form(self, probe, arguments, where_lines):
        self.configure(probe)
        self.assertEqual(self.arguments(), arguments)
        self.assertEqual(
            self.tree_args(), f"--device\nTEST_DEVICE\n--speed\n100000\n{where_lines}")

    def test_usb(self):
        self.check_form("usb", "BACKEND;probe;USB_PROBE;any",
                        "--backend\nprobe\n--usb_probe\nany\n")

    def test_usb_serial_number(self):
        self.check_form("usb:00C0FFEE", "BACKEND;probe;USB_PROBE;00C0FFEE",
                        "--backend\nprobe\n--usb_probe\n00C0FFEE\n")

    def test_the_only_one_on_the_network(self):
        self.check_form("net", "BACKEND;probe", "--backend\nprobe\n")

    def test_one_a_search_finds_by_name(self):
        self.check_form("net:bench probe", "BACKEND;probe;JLINK_PROBE;bench probe",
                        "--probe\nbench probe\n--backend\nprobe\n")

    def test_at_an_address(self):
        self.check_form("host:192.0.2.7", "BACKEND;probe;JLINK_IP;192.0.2.7",
                        "--host\n192.0.2.7\n--backend\nprobe\n")

    def test_at_an_address_and_port(self):
        self.check_form("host:[2001:db8::7]:4100", "BACKEND;probe;JLINK_IP;[2001:db8::7]:4100",
                        "--host\n[2001:db8::7]:4100\n--backend\nprobe\n")

    def test_the_chips_commands_the_key_and_the_speed(self):
        self.configure("usb", TEST_CONNECT_COMMANDS=";".join(RP_LIKE), TEST_DEBUG_KEY_FILE="/keys/chip.txt",
                       TEST_SWD_SPEED="4000")
        self.assertEqual(self.tree_args(),
                         "--device\nTEST_DEVICE\n--speed\n4000\n--backend\nprobe\n--usb_probe\nany\n"
                         "--debug_key_file\n/keys/chip.txt\n"
                         + "".join(f"--pre_reset_command\n{c}\n" for c in RP_LIKE))

    def test_values_that_name_no_probe(self):
        for bad in ("jlink", "usb:1234", "usb:0123456G", "net:", "host:", "host:a b", "USB", "192.0.2.7"):
            result = self.cmake(bad)
            self.assertNotEqual(result.returncode, 0, bad)
            self.assertIn(
                f'KVASIR_DEBUG_PROBE "{bad}" names no Kvasir debug probe', result.stderr)
            self.assertIn("usb:<serial>", result.stderr)
            self.assertIn("host:<address>[:<port>]", result.stderr)

    def test_a_tree_without_the_host_tools(self):
        result = self.cmake("usb", TEST_NO_TOOL="ON")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "uc_log's host tools are not part of this tree", result.stderr)

    @unittest.skipUnless(CAN_BUILD, "needs ninja or make")
    def test_the_targets_run_the_tool(self):
        self.configure("host:192.0.2.7")
        build = str(self.build.resolve())
        # a flash: the image's own printer arguments (its files, RAM image or not, are in them)
        for image in ("img_a", "img_b"):
            self.assertEqual(self.run_target(f"flash_{image}"),
                             [build, "flash", "--args_file", f"{build}/{image}.printer_args"])
        # reset and connect: the tree's chip and probe, no image's files
        self.assertEqual(self.run_target("reset"), [
                         build, "reset", "--args_file", f"{build}/debug_probe.args"])
        self.assertEqual(self.run_target("connect"), [
                         build, "attach", "--args_file", f"{build}/debug_probe.args"])

    @unittest.skipUnless(CAN_BUILD, "needs ninja or make")
    def test_a_failing_tool_fails_the_target(self):
        self.tool.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(3)\n")
        self.configure("usb")
        for target in ("flash_img_a", "reset", "connect"):
            result = subprocess.run(["cmake", "--build", str(self.build), "--target", target],
                                    capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0, target)


if __name__ == "__main__":
    unittest.main()
