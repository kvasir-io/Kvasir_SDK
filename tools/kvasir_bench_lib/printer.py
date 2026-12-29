"""The printer: the uc_log_printer processes (from their argv), starting and stopping one, its control socket, the
build guard, and reading target memory through it. kvasir_bench never opens a probe itself."""
import atexit
import json
import os
import signal
import socket
import string
import subprocess
import threading
import time
import typing
from pathlib import Path

from uc_log_client import (READ_BYTES, Connection, ControlError, alive, control_socket_path,  # noqa: E402
                           message_line, read_bytes, req_messages, req_read, req_status, request,
                           status_text)
from uc_log_printer_probe import OTHER, SAME, UNKNOWN, Now, Where, compare, where, where_now  # noqa: E402

from . import die, note, owners, refuse
from .trees import Tree, hex_build_id

PRINTER = "kvasir_uc_log/uc_log_printer_host_build/uc_log_printer"
# the one-shot client of a Kvasir debug probe, built beside the printer (uc_log host/probe_tool.cpp)
PROBE_TOOL = "kvasir_uc_log/uc_log_printer_host_build/uc_log_probe_tool"


class Printer(typing.NamedTuple):
    """A running uc_log_printer, from its argv (the NUL-split /proc/<pid>/cmdline, so an argument
    with a space stays one)."""
    pid: int
    argv: list[str]
    age: float          # seconds
    cwd: Path | None    # /proc/<pid>/cwd, to resolve a relative --log_dir; None when unreadable

    @classmethod
    def from_proc(cls, proc: Path) -> "Printer | None":
        """The printer behind a /proc/<pid> directory; None for any other process. Raises OSError
        for one that is gone or unreadable."""
        argv = [a.decode(errors="replace") for a in (
            proc / "cmdline").read_bytes().split(b"\0")[:-1]]
        # The program's NAME holds `uc_log_printer` (a copy kept as uc_log_printer_frozen counts too). Not its
        # path: every tool of uc_log's host build runs from .../uc_log_printer_host_build/, and uc_log_probe_tool
        # there, mid-flash, read as a printer with a window on "any" J-Link - it held every USB J-Link for other
        # sessions and made `cycle` refuse.
        if not argv or "uc_log_printer" not in Path(argv[0]).name:
            return None
        try:
            cwd = Path(os.readlink(proc / "cwd"))
        except OSError:
            cwd = None
        return cls(int(proc.name), argv, time.time() - proc.stat().st_mtime, cwd)

    def value(self, flag: str) -> str | None:
        """The last value of `flag`, given as `flag value` or `flag=value` (cxxopts takes both)."""
        found = None
        for i, a in enumerate(self.argv[1:], 1):
            if a == flag and i + 1 < len(self.argv):
                found = self.argv[i + 1]
            elif a.startswith(flag + "="):
                found = a[len(flag) + 1:]
        return found

    @property
    def log_dir(self) -> Path | None:
        v = self.value("--log_dir")
        if not v:
            return None
        p = Path(v)
        if not p.is_absolute() and self.cwd is not None:
            p = self.cwd / p
        return p.resolve()      # not strict: a directory that is gone still compares

    @property
    def host(self) -> str:
        return self.where.host

    @property
    def backend(self) -> str:
        """"probe": it sits on a Kvasir debug probe; "jlink": on a J-Link."""
        return self.where.backend

    @property
    def usb_probe(self) -> str:
        """A Kvasir probe on USB: "any" or its serial number; "" for one on the network, and for a J-Link."""
        return self.where.usb_probe

    @property
    def probe(self) -> str:
        """Which probe it sits on. A J-Link: `ip:<host>`, a probe's nickname or serial, or whichever one
        USB probe there is. A Kvasir probe: `kvasir usb`, `kvasir usb:<serial>`, `kvasir host:<address>`,
        `kvasir net:<name>`, or `kvasir net` - the one a search finds."""
        backend, usb_probe, host, name = self.where
        if backend == "probe":
            if usb_probe:
                return "kvasir usb" if usb_probe == "any" else f"kvasir usb:{usb_probe.upper()}"
            if host:
                return f"kvasir host:{host}"
            return f"kvasir net:{name}" if name else "kvasir net"
        return f"ip:{host}" if host else (name or "(any usb)")

    @property
    def where(self) -> Where:
        """The probe it is on, to compare with a tree's (uc_log_printer_probe). Without a window: the one its arguments
        name. In a window a person connects it to another one, of either kind, and its arguments stay: such a printer
        is asked, and only one that does not answer is taken by them."""
        started = where(self.argv)
        return told_where(self, started) if self.has_window else started

    @property
    def has_window(self) -> bool:
        return "--disable_ui" not in self.argv

    @property
    def command_line(self) -> str:
        """For messages only, never for matching."""
        return " ".join(self.argv)

    def alive(self) -> bool:
        return runs(self.pid)


# what the printers with a window answered told_where, by their control socket: (when, the answer; None: it did not say)
_told: dict[Path, tuple[float, Now | None]] = {}
# how long an answer holds: a command compares a printer's probe many times over at one moment, and one that watches a
# board for long must see a person connect to another
TOLD_SECONDS = 0.5


# how long a command that changes the board waits for a printer to say which board that is
ACT_TOLD_TIMEOUT = 10.0


def told_where(p: Printer, started: Where) -> Where:
    """The probe printer `p` says it is on, `started` when it does not say - to list and to look; what changes a board
    asks anew (check_serving). One that hangs is waited for once."""
    if p.log_dir is None:
        return started
    control = control_socket_path(p.log_dir)
    at, told = _told.get(control, (None, None))
    if at is None or (told is not None and time.monotonic() - at >= TOLD_SECONDS):
        try:
            told = where_now(request(control, req_status(), 2))
        except (ControlError, KeyError, OSError):
            told = None
        _told[control] = time.monotonic(), told
    # (never connected elsewhere: as its arguments name it, for a message)
    return told.where if told and told.changes else started


def printers() -> list[Printer]:
    """Every uc_log_printer running."""
    found = []
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            if (p := Printer.from_proc(proc)) is not None:
                found.append(p)
        except OSError:
            pass
    return found


def printers_of(tree: "Tree") -> list[Printer]:
    """The printers that serve this target: the same log directory, compared as paths (a substring
    test took x_release_log's printer for x_release's)."""
    mine = tree.log_dir.resolve()
    return [p for p in printers() if p.log_dir == mine]


def on_probe_of(tree: Tree, p: Printer) -> tuple[str, str] | None:
    """Printer `p` and the probe a printer of `tree` sits on, as far as the names say: ("held", why) - p has
    that probe to itself, none starts beside it; ("shared", why) - p is one client of it, a Kvasir debug probe on
    the network, which takes several; None - another probe."""
    if p.backend == "probe" or tree.backend == "probe":
        # A Kvasir probe is no J-Link, and over the network it takes several sessions: two printers on it are two
        # clients. On USB one program has its interfaces.
        if tree.backend != "probe" or p.backend != "probe":
            return None
        if usb_probe_shared(tree.usb_probe, p.usb_probe):
            return "held", (f"{tree.probe_text} is held by printer {p.pid}: {p.command_line[:120]}\n"
                            "  on USB one program has a Kvasir probe; over the network several printers share it "
                            "(--debug-probe net / host:<address>, or KVASIR_DEBUG_PROBE of the tree)")
        if not tree.usb_probe and not p.usb_probe and (tree.host, tree.probe) == (p.host, p.where.probe):
            return "shared", f"printer {p.pid} is another client of {tree.probe_text}"
        return None
    other = p.probe
    if other.startswith("ip:") or tree.host:
        if tree.host and other == f"ip:{tree.host}":
            return "held", f"the J-Link at {tree.host} is held by printer {p.pid}: {p.command_line[:120]}"
        return None   # a network J-Link is another probe
    if other in (tree.probe, "(any usb)") or not tree.probe:
        return "held", (f"probe '{tree.probe or 'any'}' is held by printer {p.pid}: {p.command_line[:120]}\n"
                        "  stop it first (kvasir_bench.py printer status / stop): two printers on one "
                        "target fight over its RTT buffer")
    return None


def jlink_serial(name: str, on_usb: list[tuple[str, str, str]]) -> str:
    """A USB J-Link's serial number for the name a printer or a tree gives it (nickname or serial number), from the
    J-Links on USB; the name itself when none of them has it."""
    for serial, _product, nick in on_usb:
        if name and (name == nick or name.lstrip("0") == serial):
            return serial
    return name


def same_probe(tree: Tree, p: Printer) -> str:
    """Whether printer `p` sits on the probe a printer of `tree` sits on."""
    return same_where(tree.where, p.where)


def same_where(mine: Where, theirs: Where) -> str:
    """Whether two names are one probe: SAME, OTHER or UNKNOWN (uc_log_printer_probe compare), with what USB tells
    where the arguments alone do not - a J-Link's nickname and serial number are one probe, and "whichever is on USB"
    is the one probe that is there."""
    if mine.backend == theirs.backend == "jlink" and not (mine.host or theirs.host):
        on_usb = probes_on_usb()
        # (no name with one there is that one - not whichever the other name means, a J-Link on the network has one too)
        only = on_usb[0][0] if len(on_usb) == 1 else ""
        return compare(mine._replace(probe=jlink_serial(mine.probe, on_usb) or only),
                       theirs._replace(probe=jlink_serial(theirs.probe, on_usb) or only))
    answer = compare(mine, theirs)
    if answer == UNKNOWN and mine.usb_probe and theirs.usb_probe and len(debug_probes_on_usb()) <= 1:
        return SAME
    return answer


def serving_elsewhere(tree: Tree) -> list[str]:
    """One sentence for every printer that serves the target (its log directory) from another probe than the tree's
    target is on now: the tree was pointed at another probe after it started, a person connected it to another one in
    its window, or this call names one (--debug-probe, --jlink)."""
    return [f"printer {p.pid} serves {tree.target} on {p.where.text}, and {tree.target} is on {tree.probe_text} now"
            for p in printers_of(tree) if same_probe(tree, p) == OTHER]


def check_serving(tree: Tree, acts: bool) -> None:
    """Every command goes through the printer that serves the target - which is found by its log directory, on
    whatever probe it is. On another probe than the tree's it has another board (or another way to this
    one): a command that changes the board is refused, one that looks says whose answers these are."""
    cure = (f"Stop it first (kvasir_bench.py printer stop {tree.build} {tree.target}; one with a window: close it, or "
            "connect it back there) - the command then starts a printer on the tree's probe")
    for text in serving_elsewhere(tree):
        if acts:
            refuse(
                f"{text}: through it this would change the board on ITS probe. {cure}")
        note(f"{text}: what follows comes from that printer")
    if not acts:
        return
    # A window connects to another probe at any time. So it is asked now, and the request that follows carries the
    # number of the connection looked at: the printer refuses it when that is over (tree.changes, req_flash). And once
    # it was connected elsewhere, "the names do not tell" is no yes any more.
    tree.changes = None
    for p in printers_of(tree):
        if not p.has_window or p.log_dir is None:
            continue
        try:
            now = where_now(
                request(control_socket_path(p.log_dir), req_status(), ACT_TOLD_TIMEOUT))
        except (ControlError, KeyError, OSError) as e:
            refuse(f"printer {p.pid} has a window and does not say which probe it is on ({type(e).__name__}: {e}): it "
                   "may be another board's. Is it an older program, close it and start it anew")
        if now.changes and not certainly_on(tree, now):
            refuse(f"printer {p.pid} was connected to {now.where.text} in its window, and {tree.target} is on "
                   f"{tree.probe_text}: nothing says that this is the same board. {cure}")
        tree.changes = now.changes


def certainly_on(tree: Tree, now: Now) -> bool:
    """Whether the probe a printer says it is on is the tree's: by its name, or by the serial number of its session."""
    if same_where(tree.where, now.where) == SAME:
        return True
    mine = tree.where
    if mine.backend != "probe" or now.where.backend != "probe" or not now.serial or mine.usb_probe:
        return False
    # an address and a name: the serial number there, as a search tells it
    probes = debug_probes([], debug_probes_on_net(tree.build / PROBE_TOOL))
    there = [p.serial for p in probes
             if (p.at(mine.host) if mine.host else mine.probe in (p.name, p.serial, p.serial.lower()))]
    return there == [f"{now.serial:08X}"]


def told_serial(tree: Tree, p: Printer) -> str:
    """The serial number of the Kvasir probe printer `p` had its last session with, as it answers itself - 8 hex
    digits, upper case; "" for a printer on a J-Link, one that does not answer, and one without a session so far. A
    command asks each printer once: one that hangs is waited for."""
    if p.backend != "probe" or p.log_dir is None:
        return ""
    if p.pid not in tree.serials:
        try:
            serial = request(control_socket_path(p.log_dir),
                             req_status(), 2)["probe_serial"]
        except (ControlError, KeyError, OSError):
            serial = 0
        tree.serials[p.pid] = f"{serial:08X}" if serial else ""
    return tree.serials[p.pid]


def serial_of(tree: Tree, where: Where) -> str:
    """The serial number of the Kvasir probe a name means, 8 hex digits, upper case: the name's own, else what a
    printer that sits there answers; "" when neither tells."""
    name = where.usb_probe or ("" if where.host else where.probe)
    if len(name) == 8 and all(c in string.hexdigits for c in name):
        return name.upper()
    return next((serial for p in printers()
                 if same_where(where, p.where) == SAME and (serial := told_serial(tree, p))), "")


def same_board(tree: Tree, theirs: Where, p: Printer | None = None) -> str:
    """Whether the tree's probe and the one `theirs` names are one, for whose board it is: same_where tells two ways to
    a probe apart, but a Kvasir probe is on USB and on the network at once, and has several names there. Its serial
    number says whether both are one; where that is not known of both, UNKNOWN is the answer for two ways. p: the
    printer whose name `theirs` is; it tells its probe where the name does not ("any" of several on USB)."""
    mine, theirs = definite(
        tree.where) or tree.where, definite(theirs) or theirs
    answer = same_where(mine, theirs)
    if answer == SAME or mine.backend != "probe" or theirs.backend != "probe":
        return answer
    serials = serial_of(tree, mine), (told_serial(tree, p)
                                      if p else "") or serial_of(tree, theirs)
    if all(serials):
        return SAME if serials[0] == serials[1] else OTHER
    return UNKNOWN if bool(mine.usb_probe) != bool(theirs.usb_probe) else answer


def definite(where: Where) -> Where | None:
    """The probe a name means, named so that it stays that one: "whichever is on USB" by the serial number of the one
    that is there. None when it does not say which: several there or none, or whichever a search finds."""
    if where.host or where.probe or where.usb_probe not in ("", "any"):
        return where
    if where.backend != "probe":
        there = [serial for serial, _product, _nick in probes_on_usb()]
        return where._replace(probe=there[0]) if len(there) == 1 else None
    there = [serial for serial, _product,
             _where in debug_probes_on_usb()] if where.usb_probe else []
    return where._replace(usb_probe=there[0]) if len(there) == 1 else None


TAKE_OVER = "the same command with --take-over"


def check_claim(tree: Tree, take_over: bool = False, again: str = TAKE_OVER) -> None:
    """Refuses while another session has the tree's probe claimed; take_over: ends that claim. again: the command
    that has --take-over, where the refused one has not."""
    for claim in owners.claims():
        where = Where(*claim.where)
        same = same_board(tree, where)
        if same == OTHER or owners.same(claim.owner, owners.me()):
            continue
        if same == UNKNOWN:
            tree.say_once(f"{where.text} is claimed by {claim.text}\n  it may be the same probe as {tree.probe_text}, "
                          "the names do not tell")
            continue
        if not take_over:
            refuse(f"{tree.probe_text} is claimed by {claim.text}\n  nothing was done. Wait for its end or ask there; "
                   f"is the board yours by agreement, {again}")
        claim.end()
        note(f"ended the claim of {claim.text}")


def check_owner(tree: Tree, take_over: bool = False, serving_only: bool = False) -> None:
    """Before a command that changes the board, or a printer's life: the board is not another session's - its claim on
    the probe, its headless printer of this target or (unless serving_only) of any target on the same probe. Refuses;
    take_over: the claim ends, and the printer is this session's from now on. So is one whose owner is gone, unasked.
    A printer with a window is no reason: a person sees there what happens, and every session uses it."""
    check_claim(tree, take_over)
    mine = tree.log_dir.resolve()
    maybe = []
    for p in printers():
        if p.has_window:
            continue
        same = SAME if p.log_dir == mine else OTHER if serving_only else same_board(
            tree, p.where, p)
        if same == OTHER:
            continue
        owner = owners.printer_owner(p.log_dir, p.pid)
        if owner is None or owners.same(owner, owners.me()):
            continue
        living = owners.alive(owner)
        if same == UNKNOWN:
            if living:
                maybe.append(
                    f"printer {p.pid} on {p.where.text} ({owner.text})")
            continue
        if living:
            if not take_over:
                refuse(f"printer {p.pid} belongs to another session: {owner.text}; up {p.age / 60:.0f} min on "
                       f"{p.where.text} for {p.log_dir.name if p.log_dir else '?'}\n  nothing was done: it would cut "
                       "that session's run. Ask there, or wait until that printer is gone; is the board yours by "
                       f"agreement, {TAKE_OVER}")
            note(f"printer {p.pid} taken over from {owner.text}")
        if p.log_dir is not None:
            owners.note_printer(p.log_dir, p.pid)
    if maybe:
        tree.say_once(f"another session's printer may be on the same probe as {tree.probe_text}, the names do not "
                      f"tell: {', '.join(maybe)}")


# how long `printer start` builds the printer without a word: an up-to-date one is done long before
BUILD_QUIET_SECONDS = 2.0


def start_printer(tree: Tree) -> int:
    """A printer for the tree's target, built first; its pid. Refuses where another printer holds
    the probe."""
    # --printer-bin: a printer built elsewhere (an A/B from source snapshots, a frozen printer for a long run), used as
    # it is - not rebuilt
    given = tree.printer_bin
    exe = Path(given).absolute() if given else tree.build / PRINTER
    # Always built, not only when missing: the binary must take every option the tree's log command passes. Up to
    # date this is a ~0.1 s no-op; `just log` does the same through log_<target>'s dependency.
    # Its output is shown only when it fails, so one that takes longer is said.
    build = ["true"] if given else ["cmake", "--build",
                                    str(tree.build), "--target", "uc_log_printer"]
    longer = threading.Timer(BUILD_QUIET_SECONDS, note, [
        f"building the printer first ({' '.join(build)}): a minute or more where much of uc_log changed"])
    longer.daemon = True
    longer.start()
    try:
        built = subprocess.run(build, capture_output=True, text=True)
    finally:
        longer.cancel()
    if built.returncode != 0:
        die(f"the printer does not build: cmake --build {tree.build} --target uc_log_printer\n"
            + (built.stdout + built.stderr)[-2000:])
    if not exe.is_file():
        if given:
            die(f"--printer-bin {given}: no such file")
        die(f"{exe} does not build: cmake --build {tree.build} --target uc_log_printer")
    check_claim(
        tree, again=f"kvasir_bench.py printer start {tree.build} {tree.target} --take-over")
    if control_socket(tree) is not None:
        die(f"a printer already serves {tree.target} ({control_socket_path(tree.log_dir)}): use it "
            "- flash, log, peek ... go through it, whoever started it")
    for p in printers():
        there = on_probe_of(tree, p)
        if there is not None and there[0] == "held":
            die(there[1])
    tree.log_dir.mkdir(parents=True, exist_ok=True)
    cmd = tree.printer_command(exe)
    # Its output is printer.out once it is known to stay: another session may start one at this moment too, the
    # printers' lock ends one of the two, and that one's must not replace the other's.
    said = tree.log_dir / f"printer.out.{os.getpid()}"
    # own session: the printer outlives the shell that started it
    with open(said, "w") as out:
        proc = subprocess.Popen(cmd, cwd=tree.build, stdout=out, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, start_new_session=True)
    owners.note_printer(tree.log_dir, proc.pid)
    time.sleep(1.5)
    if proc.poll() is not None:
        text = said.read_text(errors="replace")[-600:]
        said.unlink()
        (tree.log_dir / f"owner.{proc.pid}.json").unlink(missing_ok=True)
        die(f"the printer exited at once:\n{text}")
    said.replace(tree.log_dir / "printer.out")
    return proc.pid


def usb_probe_shared(mine: str, theirs: str, on_usb: typing.Callable[[], list] | None = None) -> bool:
    """Whether two printers' --usb_probe values ("any", a serial number, "" = not on USB) are the same Kvasir probe
    on USB: the same serial number, or one of them takes any and there is at most one to take."""
    if not mine or not theirs:
        return False
    if mine != "any" and theirs != "any":
        return mine.upper() == theirs.upper()
    return len((on_usb or debug_probes_on_usb)()) <= 1


def runs(pid: int) -> bool:
    """Whether the process still runs. One that has ended and was not waited for keeps its /proc entry, for good where
    process 1 waits for nobody (a container); its files and its probe are closed already."""
    return owners.process(pid) is not None


def stop_pid(pid: int) -> bool:
    """SIGINT, then up to 10 s for it to go; whether it went."""
    try:
        os.kill(pid, signal.SIGINT)
    except ProcessLookupError:
        return True
    end = time.monotonic() + 10
    while time.monotonic() < end and runs(pid):
        time.sleep(0.05)
    return not runs(pid)


_started_here: list[int] = []


def _stop_started_here() -> None:
    for pid in _started_here:
        stop_pid(pid)
        note(f"stopped printer {pid} again (started for this command)")


def another_image(tree: Tree, firmware: dict) -> str | None:
    """Why the board does not run this tree's hex, from the firmware check in the printer's status; None: it does, or
    nothing says that it does not. "earlier": the printer decodes with the files it kept of the build before - the ELF
    here is the new one's. "unchecked": it could not read the target; the build it goes on with may be a kept one
    too."""
    if firmware["state"] == "different":
        return f"the board does not run this tree's {tree.target} (its flash differs from the hex file)"
    if firmware.get("build") is None:
        return None
    tree_build = hex_build_id(tree)
    board = f"{firmware['build']:08x}"
    if board == tree_build:
        return None
    if firmware["state"] == "unchecked":
        return (f"the printer could not check the board's firmware, and the build it takes it for ({board}) is not "
                f"this tree's {tree.target} ({tree_build})")
    return (f"the tree's {tree.target} was rebuilt since the board was flashed (board {board}, "
            f"tree {tree_build})")


def check_build(tree: Tree, control: Path, stale_ok: bool) -> None:
    """Symbols come from the tree's ELF: on a board that runs another build their addresses are
    wrong, and every value read there is plausible nonsense. The printer knows what the board
    runs (its firmware check at session start); refuse unless it is this tree's hex."""
    firmware = request(control, req_status())["firmware"]
    problem = another_image(tree, firmware)
    if problem is None:
        if firmware["state"] == "unchecked":
            note(
                "the printer could not check the board's firmware; the symbols are taken on trust")
        return
    if not stale_ok:
        refuse(f"{problem}: symbols may have moved - flash it (kvasir_bench.py flash), or pass --stale-ok to read "
               "anyway")
    note(f"{problem}: symbols may have moved; reading anyway (--stale-ok)")


def check_map(tree: Tree, answer: dict) -> None:
    """A records answer comes from the printer's map: another printer's (another target's) map would decode any
    address as plausibly as this one. Not a stale board (check_build's --stale-ok), a wrong printer: no way past."""
    used = Path(answer["map"]["path"])
    if used.resolve() != tree.map_file.resolve():
        die(f"the printer decodes with {used}, not this tree's map {tree.map_file}")


# ---- the printer's control socket (uc_log_client speaks it) ------------------------------------


def control_socket(tree: Tree) -> Path | None:
    """The control socket of this target's printer, if one runs and answers a ping there. A malformed answer stops
    the tool."""
    control = control_socket_path(tree.log_dir)
    try:
        # not alive: no socket, or a killed printer's file
        return control if alive(control) else None
    except ControlError as e:
        die(f"{control}: {e}")


# the printer's MessageLog::historyKept: how many status messages its `messages` request can answer with
MESSAGES_KEPT = 1000


def status_messages(tree: Tree, count: int) -> list[str]:
    """The printer's Messages tab, newest `count` lines, oldest first: from the running printer's
    control socket, else from the newest <stamp>.status.log next to the .rttlog."""
    control = control_socket(tree)
    if control:
        try:
            return [message_line(m) for m in request(control, req_messages(count))["messages"]]
        except (OSError, ControlError):
            pass
    files = sorted(tree.log_dir.glob("*.status.log"),
                   key=lambda f: f.stat().st_mtime)
    if not files:
        return []
    return files[-1].read_text(errors="replace").splitlines()[-count:]


def set_mark(tree: Tree, control: Path | None) -> None:
    """Remember where the printer's log is now: wait-for and `log --since-mark` start here."""
    mark = tree.log_dir / "mark"
    forget_undone(tree.log_dir)
    try:
        status = request(control, req_status()) if control else None
    except (OSError, ControlError):
        status = None
    if status is None or "log_seq" not in status:
        # a printer started later holds only lines after this
        mark.unlink(missing_ok=True)
        return
    mark.write_text(json.dumps(
        {"started_us": status["started_us"], "seq": status["log_seq"]}))


def undone_notes(log_dir: Path) -> list[Path]:
    """This session's note of a flash or reset that did not happen (note_undone); a gone session's is removed."""
    mine = []
    for file in sorted(log_dir.glob("undone.*.json")):
        owner = owners.owner_in(owners.read_json(file))
        if owner is not None and owners.same(owner, owners.me()):
            mine.append(file)
        elif owner is None or not owners.alive(owner):
            file.unlink(missing_ok=True)
    return mine


def forget_undone(log_dir: Path) -> None:
    for file in undone_notes(log_dir):
        file.unlink(missing_ok=True)


def note_undone(log_dir: Path, text: str) -> None:
    """A flash or a reset was asked for and has not happened (`text`). The mark is still the one before it, and the
    lines behind that mark are the boot before: a wait-for that follows would take one of them for the answer. So the
    place in the log is noted, for this session alone - the mark may be another one's - and mark_seq starts there.
    It is written before the command does anything: one that is killed says nothing any more."""
    forget_undone(log_dir)
    try:
        status = request(control_socket_path(log_dir), req_status())
        content = {"owner": owners.roots_of(owners.me()), "started_us": status["started_us"],
                   "seq": status["log_seq"], "text": text}
        owners.write_json(
            log_dir / f"undone.{owners.me().roots[0].pid}.json", content)
    except (OSError, KeyError, ControlError):
        pass    # no printer: no log with a line of the boot before


def say_undone(log_dir: Path, text: str) -> None:
    """How the flash or reset of note_undone ended, the place in the log kept."""
    notes = undone_notes(log_dir)
    if not notes:
        note_undone(log_dir, text)      # its printer came later
    for file in notes:
        owners.write_json(file, {**owners.read_json(file), "text": text})


def mark_seq(tree: Tree, control: Path, done: bool = False) -> int:
    """The log line wait-for and `log --since-mark` start at: the mark in this printer's log, or the moment of this
    session's flash or reset since then that did not happen - which is said. done: the last one that did. 0 when the
    printer started after it."""
    try:
        started = request(control, req_status()).get("started_us")
    except (OSError, ControlError):
        return 0
    for file in [] if done else undone_notes(tree.log_dir):
        undone = owners.read_json(file)
        if undone.get("started_us") == started:
            note(
                f"{undone.get('text')}: only the log since then counts, a line from before it is no answer to it")
            return undone.get("seq", 0)
    mark = owners.read_json(tree.log_dir / "mark")
    return mark.get("seq", 0) if mark.get("started_us") == started else 0


def need_printer(tree: Tree, what: str, acts: bool = False) -> Path:
    """The printer's control socket. kvasir_bench never opens a probe itself: every access goes
    through the printer that holds it. With none running for this target, one is started for this
    command and stopped again at its end (a printer from `printer start` or `just log` stays).
    acts: the command changes the board - refused through a printer on another probe than the tree's
    (check_serving)."""
    control = control_socket(tree)
    if control is not None:
        check_serving(tree, acts)
        return control
    # a printer of this target that does not answer yet (starting, or restarting its connection): wait for it and use
    # it - never a second printer beside it (two on one probe fight over its RTT buffer)
    serving = printers_of(tree)
    if serving:
        end = time.monotonic() + 15
        while time.monotonic() < end and any(p.alive() for p in serving):
            if (control := control_socket(tree)) is not None:
                check_serving(tree, acts)
                return control
            time.sleep(0.1)
        if any(p.alive() for p in serving):
            refuse(f"printer {', '.join(str(p.pid) for p in serving)} serves {tree.target} but its control socket does not "
                   f"answer after 15 s - not starting a second one beside it; see {tree.log_dir / 'printer.out'}, or "
                   "stop it (kvasir_bench.py printer stop)")
    pid = start_printer(tree)
    if not _started_here:
        atexit.register(_stop_started_here)
    _started_here.append(pid)
    end = time.monotonic() + 15
    while (control := control_socket(tree)) is None:
        if time.monotonic() > end or not runs(pid):
            die(f"the printer started for {what} has no control socket; "
                f"{tree.log_dir / 'printer.out'}:\n" + (tree.log_dir / "printer.out").read_text()[-600:])
        time.sleep(0.1)
    note(
        f"started printer {pid} for {what} (none ran for {tree.target}); it stops again at the end")
    return control


def firmware_line(tree: Tree, control: Path) -> str:
    answer = request(control, req_status())
    tree_id = hex_build_id(tree)
    build = answer["firmware"].get("build")
    note = ""
    if build is not None and f"{build:08x}" != tree_id:
        note = f"  (the tree's hex is now {tree_id}: built since, not flashed)"
    return f"target {status_text(answer)}{note}"


def need_ram_image_printer(tree: Tree, control: Path | None, what: str) -> None:
    """A RAM_ONLY image goes through a printer only if that printer starts it by hand
    (--ram_image: download, then VTOR/MSP/xPSR/PC from its vector table, no reset). Any other
    printer resets the target after the download, the boot ROM then boots flash, and the image is
    lost; its `status` says `ram_image` false."""
    if control is None or not tree.ram_image():
        return
    try:
        status = request(control, req_status())
    except ControlError as e:
        die(f"status of the printer: {e}")
    if status.get("ram_image"):
        return
    refuse(f"{tree.target} is a RAM_ONLY image and the running printer would {what} it with a "
           f"reset (the boot ROM then runs flash, not the image) - it is started without --ram_image: restart it "
           f"(printer stop / printer start {tree.build} {tree.target}, or just log after cmake has run again in "
           f"{tree.build})")


def read_chunked(ask: typing.Callable[[dict], dict], address: int, size: int, on_error: str = "die") -> bytes | None:
    """Any amount of target memory through one connection's `ask`, the most a request may carry (READ_BYTES) at a
    time. A refused read dies, or gives None with on_error="none" (the gdb stub answers E01)."""
    out = b""
    while len(out) < size:
        n = min(READ_BYTES, size - len(out))
        try:
            _, data = read_bytes(ask(req_read([(address + len(out), n)])))
        except ControlError as e:
            if on_error == "none":
                return None
            die(f"read through the printer: {e}")
        out += data[0]
    return out


def events(stream: Connection, seconds: float) -> typing.Iterator[dict]:
    """A subscription's events until `seconds` have passed, or the printer stays quiet for the rest of them; what a
    `dropped` event means is the caller's (wait-for fails, metrics only notes it)."""
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        stream.sock.settimeout(max(left, 0.01))
        try:
            yield stream.next()
        except (TimeoutError, socket.timeout):
            return


def read_target(control: Path, address: int, size: int) -> bytes:
    """Any amount of target memory through the printer, on a connection of its own (a Session keeps one:
    Session.read_bytes)."""
    with Connection(control, 5) as c:
        return read_chunked(c.ask, address, size)


def probes_on_usb(root: Path = Path("/sys/bus/usb/devices")) -> list[tuple[str, str, str]]:
    """(serial, product, nickname) of every SEGGER J-Link on USB, from sysfs: no J-Link tool, so
    nothing touches a probe a printer holds. A probe with a nickname names itself
    `J-Link_<nickname>` in its USB product string."""
    found = []
    for vendor in sorted(root.glob("*/idVendor")):
        try:
            if vendor.read_text().strip() != "1366":   # SEGGER
                continue
            serial = (vendor.parent / "serial").read_text().strip().lstrip("0")
            product = (vendor.parent / "product").read_text().strip()
        except OSError:
            continue
        nick = product.removeprefix(
            "J-Link_") if product.startswith("J-Link_") else ""
        found.append((serial, product.replace("_", " "), nick))
    return found


class DebugProbe(typing.NamedTuple):
    """A Kvasir debug probe that is there: on USB (sysfs), answering a search on the network (uc_log_probe_tool
    list), or both - one probe, by its serial number."""
    serial: str                 # 8 hex digits, upper case
    # where on USB (its sysfs name, `1-10`); "" when not on USB
    usb: str = ""
    product: str = ""           # its USB product string
    name: str = ""              # the name it answers a search with
    address: str = ""           # where it answered from; "" when it did not answer
    control_port: int = 0
    # how many clients it has (printers, tools); None when it did not answer
    sessions: int | None = None
    build: str = ""             # its firmware's build
    # False: its firmware speaks another version of the probe protocol than this tree's uc_log_probe_tool
    same_protocol: bool = True

    def at(self, host: str) -> bool:
        """Whether `--host` names it: an address or address:port ([v6]:port); the probe says its address alone."""
        return bool(self.address) and host in (self.address, f"{self.address}:{self.control_port}",
                                               f"[{self.address}]:{self.control_port}")

    def held_by(self, p: Printer, alone_on_usb: bool, alone_on_net: bool) -> bool:
        """Whether printer `p` sits on this probe, by the name it has for it."""
        if p.backend != "probe":
            return False
        if p.usb_probe:
            return bool(self.usb) and (p.usb_probe.upper() == self.serial or (p.usb_probe == "any" and alone_on_usb))
        if p.host:
            return self.at(p.host)
        name = p.where.probe
        if name:
            return bool(self.address) and name in (self.name, self.serial, self.serial.lower())
        return bool(self.address) and alone_on_net


def debug_probes_on_usb(root: Path = Path("/sys/bus/usb/devices")) -> list[tuple[str, str, str]]:
    """(serial, product, where) of every Kvasir debug probe on USB, from sysfs - no tool, nothing opens the probe
    a printer holds: the device 2e8a:0009 whose interface 0 is the probe's control channel (vendor class, protocol
    'K' - uc_log src/uc_log/probe/Usb.hpp; other firmwares use the same ids)."""
    found = []
    for vendor in sorted(root.glob("*/idVendor")):
        device = vendor.parent
        try:
            if vendor.read_text().strip() != "2e8a" or (device / "idProduct").read_text().strip() != "0009":
                continue
            if not any((i / "bInterfaceNumber").read_text().strip() == "00"
                       and (i / "bInterfaceClass").read_text().strip() == "ff"
                       and (i / "bInterfaceProtocol").read_text().strip() == "4b"
                       for i in root.glob(f"{device.name}:*") if (i / "bInterfaceProtocol").is_file()):
                continue
            serial = (device / "serial").read_text().strip().upper()
            product = (device / "product").read_text().strip()
        except OSError:
            continue
        found.append((serial, product, device.name))
    return found


def debug_probes_on_net(tool: Path) -> list[dict] | None:
    """What answers a search for Kvasir probes on the network, asked through the tree's uc_log_probe_tool (`list
    --json`: one question, no session with any probe); None when the tool is not built or fails."""
    if not tool.is_file():
        return None
    try:
        done = subprocess.run([str(tool), "list", "--json"],
                              capture_output=True, text=True, timeout=10)
        probes = json.loads(done.stdout)[
            "probes"] if done.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError):
        return None
    return [p for p in probes if p.get("on") == "net"] if probes is not None else None


def debug_probes(usb: list[tuple[str, str, str]], net: list[dict] | None) -> list[DebugProbe]:
    """The Kvasir probes that are there, one entry a probe: what USB shows and what a search told, by serial."""
    found: dict[str, DebugProbe] = {}
    for serial, product, where in usb:
        found[serial] = DebugProbe(serial, usb=where, product=product)
    for row in net or []:
        serial = str(row.get("serial", "")).upper()
        # no serial number: the probe says of itself what the tool does not know - one entry an address then
        key = serial or f"{row.get('address', '')}:{row.get('control_port', 0)}"
        found[key] = found.get(key, DebugProbe(serial))._replace(
            name=str(row.get("name", "")), address=str(row.get("address", "")),
            control_port=int(row.get("control_port", 0)), sessions=row.get("sessions"),
            build=str(row.get("build", "")), same_protocol=bool(row.get("same_protocol", True)))
    return list(found.values())


# what a printer says when its probe refuses it for another schema of the wire (uc_log host/uc_log/probe/Client.hpp)
OTHER_PROTOCOL = "speak different versions of the probe protocol"


def binary_replaced(pid: int) -> bool:
    """Whether the program a process runs was built again since it started: the file it runs is gone from its path."""
    try:
        return os.readlink(f"/proc/{pid}/exe").endswith(" (deleted)")
    except OSError:
        return False


def protocol_hint(p: Printer, same_protocol: bool | None) -> str | None:
    """What to do about a printer whose probe refuses it for its version of the probe protocol; None for one that is
    connected, or without its probe for another reason. Which of the two is the older one nothing here knows - a
    version is a hash -, so both ways are named, the likelier first. `same_protocol`: whether this tree's
    uc_log_probe_tool speaks the probe's (DebugProbe.same_protocol); None: not known - no search ran, or the probe is
    on USB alone."""
    control = control_socket_path(p.log_dir) if p.log_dir else None
    if control is None or not control.is_socket():
        return None
    try:
        status = request(control, req_status(), 2)
        if status["running"] or status["halted"]:
            return None
        if not any(OTHER_PROTOCOL in m["text"] for m in request(control, req_messages(20), 2)["messages"]):
            return None
    except (ControlError, OSError):
        return None     # print_printer says that its socket does not answer
    again = "end it and start it again (printer stop, then printer start, which builds it)"
    update = "update the probe's firmware (`just update` in its checkout)"
    # the tree has a program newer than this printer: the tool that speaks the probe's version, or the printer itself
    advice = (f"{again}; if that does not help, {update}" if same_protocol or binary_replaced(p.pid) else
              f"if the probe was updated since this printer was built, {again}; else {update}")
    return f"IT AND ITS PROBE SPEAK DIFFERENT VERSIONS OF THE PROBE PROTOCOL: {advice}"


def print_printer(p: Printer) -> None:
    log_dir = p.log_dir
    line = f"    printer {p.pid}, up {p.age:.0f} s, {log_dir or ''}"
    control = control_socket_path(log_dir) if log_dir else None
    if control and control.is_socket():
        try:
            line += "\n        " + \
                status_text(request(control, req_status(), 2))
        except ControlError as e:
            line += f"\n        (its control socket answered: {e})"
        except OSError:
            line += "\n        (its control socket does not answer)"
    else:
        line += "\n        (no control socket)"
    owner = owners.printer_owner(log_dir, p.pid)
    if owner is not None:
        whose = "yours" if owners.same(owner, owners.me()) else \
            owner.text if owners.alive(
                owner) else f"{owner.text}, gone: nobody's now"
        line += f"\n        started by: {whose}"
    if log_dir:
        logs = sorted(log_dir.glob("*.rttlog"),
                      key=lambda f: f.stat().st_mtime)
        if logs:
            line += f"\n        last log line {time.time() - logs[-1].stat().st_mtime:.0f} s ago"
    print(line)
