#!/usr/bin/env python3
"""Post-link report: which flash functions does the hot code call that carry no mark?

KVASIR_HOT_FUNC puts a function in RAM (HOT_FUNCS ram), KVASIR_WARM_FUNC the small ones it calls (WARM_FUNCS ram). A
function somebody adds later to that code carries neither, and one the compiler no longer inlines loses its place with
its caller. Nothing fails then: it lies in flash wherever the link puts it and may take a line of the XIP cache in every
pass. This names it.

Followed are the direct calls and branches of every function in the input sections .hotfunc*, through the linker's
long-branch thunks. A callee in flash is reported unless it is gnu::cold (.text.unlikely*): a rare path stays where it
is. Not seen: a call through a pointer, and one inlined away (which runs with its caller).

    warm_funcs.py <elf> <map> [--output REPORT] [--symbolizer TOOL] [--cxxfilt TOOL]
    warm_funcs.py --accepted LIST REPORT...

The map (lld's --Map) says which input section a function came in. The report has the size of the marked functions and,
per function, octets, callers, name, the first caller, where it is defined. A finding fails nothing: exit code 0, or 2
for a bad input or an image without a marked function. In a build kvasir_postlink.py runs it for an image with
WARM_FUNCS and writes <name>_warm.txt.

The second form is for CI: LIST holds the names somebody has looked at and left without a mark (a rare path, or one too
small to matter), one a line without template arguments and parameters, `*` as in a file name, `#` begins a comment. A
function of the REPORTs that it does not hold is named: exit code 1. An entry that no report has fails nothing: another
compiler's inlining always leaves some.
"""

import argparse
import fnmatch
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True      # no __pycache__ in cmake/tools
sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_ram_funcs import DATA, Image, Regions, demangler, load  # noqa: E402

PLACED = re.compile(r'\.hotfunc')
WARM = re.compile(r'\.hotfunc\.warm')
COLD = re.compile(r'\.text\.unlikely')
THUNK = re.compile(r'__Thumb\w*Thunk_|__ARM\w*Thunk_')
INPUT_SECTION = re.compile(
    r'\s*([0-9a-f]+)\s+[0-9a-f]+\s+([0-9a-f]+)\s+\d+\s+\S.*:\((\.[^)]*)\)$')


def input_sections(text):
    """[(start, end, name)] of the map's input sections with a size, by address."""
    found = (INPUT_SECTION.match(line) for line in text.splitlines())
    return sorted((int(m[1], 16), int(m[1], 16) + int(m[2], 16), m[3]) for m in found if m and int(m[2], 16))


def start_of(function):
    return function['value'] & ~1


def callees(image, function):
    """The functions `function` calls or branches to, thunks followed."""
    found, todo, seen = set(), [function], set()
    while todo:
        at = todo.pop()
        first, end = start_of(at), start_of(at) + at['size']
        seen.add(first)
        for _, target, how in image.references(at):
            through = bool(THUNK.match(at['name']))
            if how.startswith(DATA) or first <= target < end or ('=function' in how and not through):
                continue
            callee = image.function_at(target)
            if callee is None or start_of(callee) in seen:
                continue
            if THUNK.match(callee['name']):
                todo.append(callee)
            else:
                found.add(start_of(callee))
    return found


def unmarked(elf, sections):
    """(the marked functions' octets, {address of a flash function that hot or warm code calls: its callers})"""
    image, flash = Image(elf), Regions(elf).is_flash
    placed, cold = ([(a, e) for a, e, name in sections if kind.match(name)]
                    for kind in (PLACED, COLD))

    def inside(ranges, address):
        return any(a <= address < e for a, e in ranges)
    calls = {}
    for f in image.functions:
        if inside(placed, start_of(f)) and not THUNK.match(f['name']):
            for callee in callees(image, f):
                if flash(callee) and not inside(cold, callee):
                    calls.setdefault(callee, []).append(f['name'])
    return sum(e - a for a, e, name in sections if WARM.match(name)), calls, image


def defined_at(tool, elf, addresses):
    """address -> file:line where its function begins, '' without a symbolizer or debug information."""
    exe = tool or next(
        (t for t in ('llvm-symbolizer',) if shutil.which(t)), None)
    if exe is None or not addresses:
        return {}
    text = subprocess.run([exe, f'--obj={elf}', '--verbose', '--no-inlines', *map(hex, addresses)],
                          capture_output=True, text=True).stdout
    where = {}
    for address, block in zip(addresses, text.strip().split('\n\n'), strict=False):
        file, line = (re.search(
            rf'Function start {what}: (.*)', block) for what in ('filename', 'line'))
        where[address] = f'{file[1]}:{line[1]}' if file and line else ''
    return where


def run(elf, path, map_path, report=None, symbolizer=None, cxxfilt=None):
    """The report on an Elf already read from `path` (kvasir_postlink.py reads it once for every step), to the file
    `report` or printed: 0, or 2 after a message. Without a function in RAM a report says so: a small image may have
    all of them inlined, and its link does not fail for that."""
    try:
        octets, calls, image = unmarked(elf, input_sections(
            Path(map_path).read_text(errors='replace')))
    except (OSError, ValueError) as e:
        print(f'warm_funcs: {e}', file=sys.stderr)
        return 2
    if not octets and not report:
        print(
            f'warm_funcs: {path}: no KVASIR_WARM_FUNC function in RAM (WARM_FUNCS ram)', file=sys.stderr)
        return 2
    name, size = demangler(cxxfilt), {start_of(f): f for f in image.functions}
    order = sorted(calls, key=lambda a: (-len(calls[a]), a))
    where = defined_at(symbolizer, path, order)
    lines = [f'{octets} octets of KVASIR_WARM_FUNC functions in RAM; called from RAM and in flash: '
             f'{len(order)} functions, {sum(size[a]["size"] for a in order)} octets',
             'octets callers  function, first caller, definition']
    pad = ' ' * 16
    lines += [f'{size[a]["size"]:6} {len(calls[a]):7}  {name(size[a]["name"])}\n'
              f'{pad}by {name(sorted(calls[a])[0])}\n{pad}at {where.get(a) or "?"}' for a in order]
    text = '\n'.join(lines) + '\n'
    if report:
        Path(report).write_text(text)
    else:
        print(text, end='')
    return 0


def plain(name):
    """A demangled function's qualified name alone: no template arguments, parameters, return type or qualifiers."""
    name = re.sub(r'operator(\(\)|\[\]|->\*?|<=>|<<=?|>>=?|[<>]=?)',
                  lambda m: 'operator' + ''.join(f'\0{ord(c):x};' for c in m[1]), name)
    name = re.sub(r'\[abi:\w+\]', '',
                  name).replace('(anonymous namespace)', '\0anonymous;')
    depth, kept = 0, []
    for c in name:
        if c in ')>':
            depth -= 1
        elif c in '(<':
            depth += 1
        elif depth == 0:
            kept.append(c)
    words = re.sub(
        r'( const| volatile| &&?| \[.*\])+(?=::|$)', '', ''.join(kept).strip()).split()
    text = (words or [name])[-1].replace('\0anonymous;',
                                         '(anonymous namespace)')
    return re.sub('\0([0-9a-f]+);', lambda m: chr(int(m[1], 16)), text)


def check(accepted, reports):
    """The functions of the reports that the list `accepted` does not hold, printed: 0 for none, 1, or 2 (bad input)."""
    try:
        known = {line.split('#')[0].strip() for line in Path(
            accepted).read_text().splitlines()} - {''}
        found = {}
        for report in reports:
            text = Path(report).read_text()
            if 'KVASIR_WARM_FUNC' not in text:
                raise ValueError(f'{report}: no report of warm_funcs.py')
            for octets, name in re.findall(r'^ *(\d+) +\d+  (\S.*)$', text, re.M):
                found.setdefault(plain(name), (int(octets), Path(report).name))
    except (OSError, ValueError) as e:
        print(f'warm_funcs: {e}', file=sys.stderr)
        return 2
    new = sorted(name for name in found if not any(
        fnmatch.fnmatchcase(name, k) for k in known))
    for name in new:
        print(f'{name}: {found[name][0]} octets in flash, called by hot code ({found[name][1]}): '
              f'mark it KVASIR_WARM_FUNC, or gnu::cold, or list it in {accepted}')
    return 1 if new else 0


def main():
    if '--accepted' in sys.argv[1:]:
        parser = argparse.ArgumentParser(
            description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
        parser.add_argument('--accepted', required=True)
        parser.add_argument('reports', nargs='+')
        args = parser.parse_args()
        return check(args.accepted, args.reports)
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('elf')
    parser.add_argument('map')
    parser.add_argument('--output')
    parser.add_argument('--symbolizer')
    parser.add_argument('--cxxfilt')
    args = parser.parse_args()
    try:
        elf = load(args.elf)
    except (OSError, ValueError) as e:
        print(f'warm_funcs: {e}', file=sys.stderr)
        return 2
    return run(elf, args.elf, args.map, args.output, args.symbolizer, args.cxxfilt)


if __name__ == '__main__':
    sys.exit(main())
