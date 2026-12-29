#!/usr/bin/env python3
"""cmake/jlink.cmake's generated J-Link Commander scripts: configures tests/jlink_scripts/project (two images through
target_add_flash_jlink) for each probe form (USB serial, USB nickname with a space, no name, IP), with and without a
chip's CONNECT_COMMANDS, and as RAM_ONLY images on an Armv6-M and an Armv8-M core, and compares <t>_flash.jlink,
<t>_flash.jlink.in, reset.jlink and connect.jlink with the expected text:

  - a download and a reset first run the chip's connect commands, then reset and halt (`r`, `h`): the flash, RAM-only
    and reset scripts are pinned byte for byte;
  - connect.jlink (`just connect`) only attaches: `connect`, no chip command, no reset, no halt;
  - no script names the probe (JLinkExe would drop the device for it): the command line does;
  - a target fails when JLinkExe stops before the end of the script, whatever its exit code says (jlink_run.py).

And a machine without JLinkExe: the tree configures, its images build, and flash_<target>, reset and connect fail with
what to do instead.

-Djlinkexe=<a program of this test's own> stands in for JLinkExe, which CI does not have. Needs cmake.

    python3 tests/jlink_scripts/test_jlink_scripts.py -v
"""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SDK = HERE.parent.parent
BUILD_TOOL = shutil.which("ninja") or shutil.which("make")
GENERATOR = "Ninja" if shutil.which("ninja") else "Unix Makefiles"
RP_LIKE = ["w4 0x40012004 0x00010000", "w4 0x4005801c 0x00000000"]

# notes its arguments and says every command it takes, as JLinkExe does; the file `ends`: "asks" ends at the first
# command with exit code 0 (what a question does to the real one), "fails" with 1
JLINKEXE = """#!{python}
import json, pathlib, sys
pathlib.Path("given").write_text(json.dumps(sys.argv[1:]))
ends = pathlib.Path("ends").read_text() if pathlib.Path("ends").exists() else ""
for command in pathlib.Path(sys.argv[-1]).read_text().splitlines():
    print("J-Link>" + command)
    if ends:
        sys.exit(ends == "fails")
"""


def nvic_clear(words):
    return "".join(f"w4 {0xE000E180 + 4 * n:#x} 0xFFFFFFFF\nw4 {0xE000E280 + 4 * n:#x} 0xFFFFFFFF\n"
                   for n in range(words))


@unittest.skipUnless(shutil.which("cmake"), "needs cmake")
class JlinkScripts(unittest.TestCase):
    def configure(self, **cache):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        build = Path(tmp.name)
        jlinkexe = build / "JLinkExe"
        jlinkexe.write_text(JLINKEXE.format(python=sys.executable))
        jlinkexe.chmod(0o755)
        args = ["cmake", "-S", str(HERE / "project"), "-B", str(build), f"-DKVASIR_SDK_DIR={SDK}",
                f"-Djlinkexe={jlinkexe}", "-DTEST_MPU=TEST_DEVICE"]
        if shutil.which("ninja"):
            args += ["-G", "Ninja"]
        args += [f"-D{k}={v}" for (k, v) in cache.items()]
        result = subprocess.run(args, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("CMake Warning", result.stderr)
        return build

    @staticmethod
    def read(build, name):
        return (build / name).read_text()

    def check(self, build, probe, extra=()):
        prepare = "connect\n" + "".join(f"{c}\n" for c in extra) + "r\nh\n"
        for image in ("img_a", "img_b"):
            self.assertEqual(self.read(build, f"{image}_flash.jlink"),
                             f"{prepare}loadfile {image}_flash.hex\nr\nh\nr\ng\nq\n")
        self.assertEqual(self.read(build, "reset.jlink"),
                         f"{prepare}r\ng\nq\n")
        # attach only: nothing on the target changes
        self.assertEqual(self.read(build, "connect.jlink"), "connect\nq\n")
        self.check_commands(build, probe)

    def check_commands(self, build, probe):
        """What each target gives JLinkExe: here a program that notes it and answers as JLinkExe does."""
        if not BUILD_TOOL:
            return
        for target, script in (("flash_img_a", "img_a_flash"), ("flash_img_b", "img_b_flash"), ("reset", "reset"),
                               ("connect", "connect")):
            code, said = self.make(build, target)
            self.assertEqual(code, 0, said)
            self.assertEqual(json.loads((build / "given").read_text()),
                             [*probe, "-If", "SWD", "-Device", "TEST_DEVICE", "-Speed", "100000", "-ExitOnError", "1",
                              "-NoGui", "1", "-CommandFile", f"{script}.jlink"], target)

    @unittest.skipUnless(BUILD_TOOL, "needs ninja or make")
    def test_a_script_that_stopped_is_a_failure(self):
        build = self.configure(TEST_JLINK_PROBE="123456789")
        for ends, code in (("asks", 0), ("fails", 1)):
            (build / "ends").write_text(ends)
            for target in ("flash_img_a", "reset", "connect"):
                got, said = self.make(build, target)
                self.assertNotEqual(got, 0, f"{ends} {target}")
                self.assertIn("J-Link>connect", said, "JLinkExe's own words")
                self.assertEqual(
                    "stopped before the end of its script" in said, code == 0, said)

    def test_usb_serial_number(self):
        self.check(self.configure(TEST_JLINK_PROBE="123456789"),
                   ["-USB", "123456789"])

    def test_usb_nickname_with_a_space(self):
        self.check(self.configure(TEST_JLINK_PROBE="My Probe"),
                   ["-USB", "My Probe"])

    def test_no_name(self):
        self.check(self.configure(), [])

    def test_a_name_cmake_takes_for_false(self):
        self.check(self.configure(TEST_JLINK_PROBE="OFF"), ["-USB", "OFF"])

    def test_ip(self):
        self.check(self.configure(TEST_JLINK_IP="192.0.2.10"),
                   ["-IP", "192.0.2.10"])

    def test_connect_commands_before_a_reset_only(self):
        self.check(self.configure(TEST_JLINK_PROBE="123456789", TEST_CONNECT_COMMANDS=";".join(RP_LIKE)),
                   ["-USB", "123456789"], RP_LIKE)

    def check_ram_only(self, cpu, words):
        build = self.configure(TEST_JLINK_PROBE="123456789", TEST_CONNECT_COMMANDS=";".join(RP_LIKE),
                               TEST_RAM_ONLY="ON", TARGET_CPU=cpu)
        prepare = "connect\n" + \
            "".join(f"{c}\n" for c in RP_LIKE) + "r\nh\n"
        for image in ("img_a", "img_b"):
            self.assertEqual(self.read(build, f"{image}_flash.jlink.in"),
                             f"{prepare}loadfile {image}_flash.hex\n{nvic_clear(words)}w4 0xE000ED08 {{vector_table}}\n"
                             "wreg MSP {initial_sp}\nwreg XPSR 0x01000000\nSetPC {reset_pc}\ng\nq\n")
        self.assertEqual(self.read(build, "reset.jlink"),
                         f"{prepare}r\ng\nq\n")
        self.assertEqual(self.read(build, "connect.jlink"), "connect\nq\n")

    def test_ram_only_armv6m(self):
        self.check_ram_only("cortex-m0plus", 1)

    def test_ram_only_armv8m(self):
        self.check_ram_only("cortex-m33", 16)

    def configure_without_jlinkexe(self, **cache):
        """A tree whose find_program() sees an empty root, whatever this machine has installed; and what cmake said."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        build = Path(tmp.name) / "build"
        empty = Path(tmp.name) / "empty"
        empty.mkdir()
        cache = {"KVASIR_SDK_DIR": SDK, "TEST_MPU": "TEST_DEVICE", "CMAKE_FIND_ROOT_PATH": empty,
                 "CMAKE_FIND_ROOT_PATH_MODE_PROGRAM": "ONLY", "CMAKE_MAKE_PROGRAM": BUILD_TOOL, **cache}
        result = subprocess.run(["cmake", "-S", str(HERE / "project"), "-B", str(build), "-G", GENERATOR]
                                + [f"-D{k}={v}" for (k, v) in cache.items()], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("CMake Warning", result.stderr)
        self.assertEqual(result.stdout.count(
            "JLinkExe not found"), 1, result.stdout)
        return build

    @staticmethod
    def make(build, target):
        result = subprocess.run(
            ["cmake", "--build", str(build), "--target", target], capture_output=True, text=True)
        return result.returncode, result.stdout + result.stderr

    @unittest.skipUnless(BUILD_TOOL, "needs ninja or make")
    def test_without_jlinkexe(self):
        build = self.configure_without_jlinkexe()
        self.assertEqual(self.make(build, "img_a")[0], 0)
        for target in ("flash_img_a", "flash_img_b", "reset", "connect"):
            code, said = self.make(build, target)
            self.assertNotEqual(code, 0, target)
            self.assertIn(
                "SEGGER's J-Link software (JLinkExe) was not found", said)
            self.assertIn(f"then configure again: cmake {build}", said)
            self.assertNotIn(".uf2", said, "a chip without .uf2 files")
        self.assertEqual(sorted(p.name for p in build.glob(
            "*.jlink*")), [], "no script nobody can run")

    @unittest.skipUnless(BUILD_TOOL, "needs ninja or make")
    def test_without_jlinkexe_a_chip_with_uf2_files(self):
        build = self.configure_without_jlinkexe(TEST_UF2_FAMILY="0x12345678")
        code, said = self.make(build, "flash_img_a")
        self.assertNotEqual(code, 0)
        self.assertIn(f"copy {build}/<target>_flash.uf2 onto the drive", said)

    @unittest.skipUnless(BUILD_TOOL, "needs ninja or make")
    def test_without_jlinkexe_the_debug_probe_only_for_its_chip(self):
        """uc_log's targetOf() (probe/ProbeTransport.hpp): a device name of the RP2350. Any other chip is not sent there."""
        for mpu, taken in (("RP2350_M33_0", True), ("RP2040_M0_0", False), ("ATSAMD21G17", False)):
            build = self.configure_without_jlinkexe(TEST_MPU=mpu)
            for target in ("flash_img_a", "reset", "connect"):
                code, said = self.make(build, target)
                self.assertNotEqual(code, 0, f"{mpu} {target}")
                self.assertEqual(
                    f"cmake -DKVASIR_DEBUG_PROBE=usb {build}" in said, taken, f"{mpu} {target}: {said}")
                self.assertEqual("Kvasir debug probe" in said,
                                 taken, f"{mpu} {target}: {said}")

    @unittest.skipUnless(BUILD_TOOL, "needs ninja or make")
    def test_without_jlinkexe_a_ram_image(self):
        build = self.configure_without_jlinkexe(TEST_RAM_ONLY="ON")
        self.assertEqual(self.make(build, "img_a")[
                         0], 0, "its build asks for no J-Link script")
        self.assertNotEqual(self.make(build, "flash_img_a")[0], 0)


if __name__ == "__main__":
    unittest.main()
