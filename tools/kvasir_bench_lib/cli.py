"""The command line: the parser built from the registry (session.command), and the exit code of every outcome."""
import argparse
import socket
import sys

from uc_log_client import ControlError  # noqa: E402

from . import commands, die, trees
from .session import COMMON, REGISTRY, refused_words, run

_ = commands   # registers every command


# the arguments a command hands on whole to another program (llvm-cov's, the chip command's): argparse.REMAINDER
_HANDED_ON = ("llvm_cov", "rest")


class _Parser(argparse.ArgumentParser):
    """A command whose last argument takes the rest of the line (argparse.REMAINDER) takes kvasir_bench's own
    options (trees.PROBE_OPTIONS) out of it again, before a `--`: after B T they are where every other command takes
    them, and llvm-cov or the chip command would refuse them or never see them."""

    def parse_known_args(self, args=None, namespace=None):
        parsed, extra = super().parse_known_args(args, namespace)
        for dest in _HANDED_ON:
            rest = getattr(parsed, dest, None)
            if rest is None:
                continue
            kept: list[str] = []
            words = iter(rest)
            for word in words:
                if word == "--":
                    kept += [word, *words]
                    break
                option, equals, given = word.partition("=")
                if option not in trees.PROBE_OPTIONS:
                    kept.append(word)
                    continue
                if not equals:
                    given = next(words, None)
                if given is None:
                    self.error(f"argument {option}: expected one argument")
                name = option.removeprefix("--").replace("-", "_")
                if getattr(parsed, name) is not None:
                    self.error(f"argument {option}: given twice")
                setattr(parsed, name, given)
            setattr(parsed, dest, kept)
        return parsed, extra


def build_parser(description: str | None) -> argparse.ArgumentParser:
    ap = _Parser(
        description=description, formatter_class=argparse.RawDescriptionHelpFormatter)
    top = ap.add_subparsers(dest="cmd", required=True)
    groups: dict[str, argparse._SubParsersAction] = {}
    for cmd in REGISTRY:
        sub = top
        if len(cmd.path) == 2:
            if cmd.path[0] not in groups:
                groups[cmd.path[0]] = top.add_parser(
                    cmd.path[0]).add_subparsers(dest="action", required=True)
            sub = groups[cmd.path[0]]
        p = sub.add_parser(cmd.path[-1])
        if cmd.target:
            p.add_argument("build")
            p.add_argument("target")
            trees.probe_options(p)
        for a in cmd.args:
            names, options = COMMON[a] if isinstance(a, str) else a
            p.add_argument(*names, **options)
        if cmd.path == ("status",):
            trees.probe_options(p)      # its B T are optional
        p.set_defaults(command=cmd)
    return ap


def main(description: str | None) -> None:
    try:
        args = build_parser(description).parse_args()
    except SystemExit as e:
        if e.code:
            refused_words(sys.argv[1:])
        raise
    # one exit code per kind of outcome (the table at the top): no tracebacks for what the
    # printer or the socket answered
    try:
        run(args.command, args)
    except ControlError as e:
        die(f"the printer answered: {e}")
    except (TimeoutError, socket.timeout):
        die("the printer did not answer in time (is it busy with a flash? `status` shows)")
    except FileNotFoundError as e:
        # a program or file, not the socket (a unix connect names none)
        if e.filename is not None:
            die(f"{e.filename}: {e.strerror}")
        die(f"the printer's socket went away: {e} (`status` shows what runs)")
    except ConnectionError as e:
        die(f"the printer's socket went away: {e} (`status` shows what runs)")
