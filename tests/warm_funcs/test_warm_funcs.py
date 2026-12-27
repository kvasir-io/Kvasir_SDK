#!/usr/bin/env python3
"""KVASIR_WARM_FUNC and cmake/tools/warm_funcs.py on warm_funcs.cpp, linked with clang and lld for a Cortex-M33: with
WARM_FUNCS ram the marked function lies in RAM beside the hot one, and what is not marked stays in flash; the report
names the functions a hot or a warm one calls in flash, with their callers and where they are defined, and nothing else
(not the rare one, not what only an unmarked function calls); without WARM_FUNCS the mark changes no byte of the image;
against a list of accepted functions the tool names what the list does not hold. A missing toolchain is a skip.

    python3 tests/warm_funcs/test_warm_funcs.py -v
"""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
SDK = HERE.parent.parent
TOOL = SDK / 'cmake' / 'tools' / 'warm_funcs.py'
sys.path.insert(0, str(SDK / 'cmake' / 'tools'))
sys.path.insert(0, str(SDK / 'tests' / 'tooling'))
import armtc  # noqa: E402
from kvasir_elf import Elf  # noqa: E402
import warm_funcs  # noqa: E402

FLAGS = ['-mcpu=cortex-m33', '-mthumb', '-std=c++26', '-Os', '-g', '-ffunction-sections', '-fdata-sections',
         '-nostdlib', '-ffreestanding', '-Wall', '-Wextra', '-Werror', f'-I{SDK / "src"}', '-Wl,--gc-sections']


class WarmFuncs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def link(self, *extra, warm=True):
        """The linked image, HOT_FUNCS ram and WARM_FUNCS as util.cmake passes them."""
        flags, exes = armtc.TOOLCHAINS['clang']
        armtc.need(self, *exes)
        elf = self.tmp / f'{len(list(self.tmp.iterdir()))}.elf'
        cmd = [*flags, *FLAGS, '-DKVASIR_HOT_FUNCS_RAM=1', *(['-DKVASIR_WARM_FUNCS_RAM=1'] if warm else []),
               f'-T{HERE / "test.ld"}', *
               extra, str(
                   HERE / 'warm_funcs.cpp'), f'-Wl,--Map={elf.with_suffix(".map")}',
               '-o', str(elf)]
        return elf, subprocess.run(cmd, capture_output=True, text=True)

    def image(self, *extra, **how):
        elf, result = self.link(*extra, **how)
        self.assertEqual(result.returncode, 0, result.stderr)
        return elf, {s['name']: s['value'] & ~1 for s in Elf(bytearray(elf.read_bytes())).symbols}

    def loaded(self, elf):
        """What of the image goes into the flash (the debug information names the command line's macros)."""
        out = elf.with_suffix('.bin')
        subprocess.run([shutil.which('llvm-objcopy') or 'arm-none-eabi-objcopy', '-O', 'binary', str(elf), str(out)],
                       check=True)
        return out.read_bytes()

    def report(self, elf):
        result = subprocess.run([sys.executable, '-B', str(TOOL), str(elf), str(elf.with_suffix('.map'))],
                                capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stderr), (0, ''))
        return result.stdout

    def test_places_and_report(self):
        elf, at = self.image()
        for name in ('hot', 'marked'):
            self.assertGreaterEqual(at[name], 0x20000000, name)
        for name in ('nobodyMarked', 'calledByTheWarm', 'rare', 'behindTheUnmarked', 'memcpy'):
            self.assertLess(at[name], 0x20000000, name)
        text = self.report(elf)
        self.assertRegex(
            text, r'^[1-9]\d* octets of KVASIR_WARM_FUNC functions in RAM; .*: 3 functions, \d+ octets\n')
        self.assertRegex(text, r'\d+ +1  nobodyMarked\n +by hot\n +at ')
        self.assertRegex(text, r'\d+ +1  memcpy\n +by hot\n +at ')
        self.assertRegex(text, r'\d+ +1  calledByTheWarm\n +by marked\n +at ')
        for name in ('rare', 'behindTheUnmarked', 'marked'):
            self.assertNotIn(f'  {name}\n', text)

    def test_names_the_place(self):
        # the group llvm-symbolizer comes with
        armtc.need(self, 'llvm-objdump')
        elf, _ = self.image()
        self.assertRegex(self.report(
            elf), r'nobodyMarked\n +by hot\n +at .*warm_funcs\.cpp:\d+\n')

    def test_accepted(self):
        elf, _ = self.image()
        report, accepted = self.tmp / 'a_warm.txt', self.tmp / 'accepted.txt'
        report.write_text(self.report(elf))

        def check(text, *reports):
            accepted.write_text(text)
            result = subprocess.run([sys.executable, '-B', str(TOOL), '--accepted', str(accepted),
                                     *map(str, reports or (report,))], capture_output=True, text=True)
            return result.returncode, result.stdout, result.stderr
        self.assertEqual(check('nobodyMarked  # looked at\n# a comment\n\ncalledByTheWarm\nmemcpy\nnoSuchFunction\n'),
                         (0, '', ''))
        self.assertEqual(check('nobody*\ncalled*Warm\nmem*\n'), (0, '', ''))
        code, out, _ = check('nobodyMarked\nmemcpy\n')
        self.assertEqual((code, out.count('\n')), (1, 1))
        self.assertRegex(
            out, r'^calledByTheWarm: \d+ octets in flash, called by hot code \(a_warm\.txt\)')
        self.assertEqual(check('')[0], 1)
        self.assertEqual(check('nobodyMarked\ncalledByTheWarm\n', accepted)[
                         0], 2)      # no report
        self.assertEqual(check('', self.tmp / 'none.txt')[0], 2)

    def test_plain_names(self):
        for name, plain in {
                'memcpy': 'memcpy',
                'A::Ring<A::Arena<2048u, true>, 14480u>::grow()': 'A::Ring::grow',
                'void A::Log<std::__2::tuple<long long>>::record<B<(A::Level)2>>(int, char const*)': 'A::Log::record',
                'A::Host<T>::owns(A::Address) const': 'A::Host::owns',
                'A::callLine(void (*)())': 'A::callLine',
                'A::Overflow::operator()()': 'A::Overflow::operator()',
                'bool std::__2::operator==[abi:fqn230105]<int>(X<int> const&, X<int> const&)': 'std::__2::operator==',
                'A::Pointer<T>::operator->() const': 'A::Pointer::operator->',
                "void A::f<B>(int) const::'lambda'(auto&)::operator()<X>(auto&) const": "A::f::'lambda'::operator()",
                '(anonymous namespace)::f(int)': '(anonymous namespace)::f'}.items():
            self.assertEqual(warm_funcs.plain(name), plain)

    def test_off(self):
        """Without WARM_FUNCS the same octets as with a source that never heard of the mark, and no report."""
        (elf, at), (plain, _) = self.image(
            warm=False), self.image('-DNO_MARK', warm=False)
        self.assertLess(at['marked'], 0x20000000)
        self.assertEqual(self.loaded(elf), self.loaded(plain))
        result = subprocess.run([sys.executable, '-B', str(TOOL), str(elf), str(elf.with_suffix('.map'))],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn('no KVASIR_WARM_FUNC function in RAM', result.stderr)
        # As the post-link step runs it, with a report to write: nothing in RAM is a report, not a failed link.
        report = self.tmp / 'none_warm.txt'
        result = subprocess.run([sys.executable, '-B', str(TOOL), str(elf), str(elf.with_suffix('.map')),
                                 '--output', str(report)], capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stderr), (0, ''))
        self.assertIn(
            '0 octets of KVASIR_WARM_FUNC functions in RAM', report.read_text())


if __name__ == '__main__':
    unittest.main()
