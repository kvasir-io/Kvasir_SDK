"""Whose a printer and a probe are. Several sessions share the boards of one PC, and a flash, a reset or a stop cuts
the run of whoever measures there. A session is told by what is there anyway: the nearest `claude` process above a
call and the process sessions between the two; without a claude the process sessions, a person's terminals counting
as one. A script it detached (setsid, nohup) stays the same one when nothing stands above it any more, if a call of
its own was made while something still did (`join`); one whose starting shell ended before its first call is a
session of its own: nothing leads from it to the claude, and it is refused what that one started. A headless printer
started by this tool is noted as its session's; a probe with no printer on it can be claimed for a time. Both end by
themselves: with their owner's last process, a claim also at its end."""
import contextlib
import fcntl
import json
import os
import time
import typing
from pathlib import Path

PROC = Path("/proc")
# one file a claim, for every build tree on this PC
CLAIMS = Path.home() / ".cache" / "kvasir_bench" / "claims"


class Process(typing.NamedTuple):
    """What /proc/<pid> says of a process."""
    pid: int
    name: str
    parent: int
    session: int
    terminal: int       # the controlling terminal's device number, 0: none
    # clock ticks since the PC's start: tells it from a later process of the same number
    started: int
    user: int = os.getuid()


def process(pid: int) -> Process | None:
    """None for one that is gone (or ended and not yet waited for)."""
    try:
        text = (PROC / str(pid) / "stat").read_text(errors="replace")
        user = (PROC / str(pid)).stat().st_uid
    except OSError:
        return None
    # the name stands in parentheses and may hold spaces and parentheses itself
    name, _, rest = text.partition("(")[2].rpartition(")")
    fields = rest.split()
    if fields[0] in ("Z", "X"):
        return None
    return Process(pid, name, int(fields[1]), int(fields[3]), int(fields[4]), int(fields[19]), user)


def pids() -> list[int]:
    return [int(p.name) for p in PROC.iterdir() if p.name.isdigit()]


def command_line(pid: int) -> str:
    try:
        raw = (PROC / str(pid) / "cmdline").read_bytes()
    except OSError:
        return ""
    return " ".join(a.decode(errors="replace") for a in raw.split(b"\0")[:-1])[:80]


class Root(typing.NamedTuple):
    """One thing an owner is known by, and lives in."""
    kind: str           # "claude", "terminal": a shell at a terminal, "script": a process session without one
    # the claude process; else the session's number, which is its first process's
    pid: int
    started: int        # that process's start; 0: it was gone already
    command: str        # its command line, for the reader

    @property
    def text(self) -> str:
        what = {"claude": f"claude {self.pid}", "terminal": f"a shell at a terminal, session {self.pid}",
                "script": f"a script, session {self.pid}"}[self.kind]
        return f"{what} ({self.command})" if self.command else what

    def same(self, other: "Root") -> bool:
        if self.kind == other.kind == "terminal":
            return True     # the terminals of a PC are one person's
        return self.pid == other.pid and (self.started == other.started or 0 in (self.started, other.started))


class Owner(typing.NamedTuple):
    """Everything it is known by, its claude first. Any one of them tells it, and it lives while any one does."""
    roots: tuple[Root, ...]

    @property
    def text(self) -> str:
        return (living(self) or self.roots)[0].text


def owner_of(pid: int) -> Owner | None:
    """The session process `pid` runs in; None when it is gone."""
    above: list[Process] = []
    at = process(pid)
    while at is not None and at.pid > 1:
        above.append(at)
        at = process(at.parent)
    if not above:
        return None
    claude = next((i for i, p in enumerate(above) if p.name == "claude"), None)
    roots: list[Root] = []
    if claude is not None:
        c = above[claude]
        roots.append(Root("claude", c.pid, c.started, command_line(c.pid)))
        # the session the claude itself runs in is that of the shell it was started from, which outlives it
        above = [p for p in above[:claude] if p.session != c.session]
    for p in above:
        # what starts programs for the whole PC (cron, sshd, the user's systemd) is no part of one of them
        if claude is None and p is not above[0] and (p.user != above[0].user or p.name == "systemd"):
            break
        if any(r.kind != "claude" and r.pid == p.session for r in roots):
            continue
        kind = "terminal" if claude is None and p.terminal else "script"
        first = process(p.session)
        roots.append(
            Root(kind, p.session, first.started if first else 0, command_line(p.session)))
        if kind == "terminal":
            break
    return Owner(tuple(roots))


def me() -> Owner:
    owner = owner_of(os.getpid())
    assert owner is not None    # this process runs
    return owner


def same(a: Owner, b: Owner) -> bool:
    return any(x.same(y) for x in a.roots for y in b.roots)


def living(owner: Owner) -> list[Root]:
    """What of it still runs: the claude process, a session with a process in it - a printer is none: one started by
    hand in a script's session stays there when the script is gone."""
    running = {p.session for p in map(
        process, pids()) if p is not None and not p.name.startswith("uc_log_printer")}

    def lives(root: Root) -> bool:
        first = process(root.pid)
        if first is not None and first.started != root.started:
            return False    # the number was given again, so no process of that session is left
        return first is not None if root.kind == "claude" else root.pid in running
    return [r for r in owner.roots if lives(r)]


def alive(owner: Owner) -> bool:
    return bool(living(owner))


# ---- notes: files that name an owner ---------------------------------------------------------


def read_json(path: Path) -> dict:
    """A note's content; {} for none, or one that cannot be read: a broken note blocks nobody."""
    try:
        content = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return content if isinstance(content, dict) else {}


def write_json(path: Path, content: dict) -> None:
    """Whole or not at all: another call may read it now."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = path.with_name(f"{path.name}.{os.getpid()}")
    fresh.write_text(json.dumps(content))
    fresh.replace(path)


@contextlib.contextmanager
def alone(directory: Path) -> typing.Iterator[None]:
    """One call at a time changes the notes of a directory. (The kernel holds the lock: it goes with the process.)"""
    directory.mkdir(parents=True, exist_ok=True)
    there = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(there, fcntl.LOCK_EX)
        yield
    finally:
        os.close(there)


def roots_of(owner: Owner) -> list[dict]:
    """An owner as a note holds it: `owner_in` reads it."""
    return [r._asdict() for r in owner.roots]


def owner_in(note: dict) -> Owner | None:
    try:
        roots = tuple(Root(**r) for r in note["owner"])
    except (KeyError, TypeError):
        return None
    return Owner(roots) if roots and all(r.kind in ("claude", "terminal", "script") for r in roots) else None


def join(note: Path) -> None:
    """Where a note's owner is this session, it is known from now on by all this call is known by. A script detached
    from its claude depends on it: a printer the claude started is the script's too, and once the shell between the
    two is gone only the script's own process session says so."""
    mine = me()

    def missing(owner: Owner | None) -> list[Root]:
        if owner is None or not same(owner, mine):
            return []
        return [r for r in mine.roots if not any(r.same(o) for o in owner.roots)]
    if not missing(owner_in(read_json(note))):
        return
    with alone(note.parent):
        content = read_json(note)
        owner = owner_in(content)
        if owner is not None and (new := missing(owner)):
            roots = sorted([*living(owner), *new],
                           key=lambda r: r.kind != "claude")
            write_json(
                note, {**content, "owner": roots_of(Owner(tuple(roots)))})


# ---- a printer's owner -----------------------------------------------------------------------


def printer_notes(log_dir: Path) -> list[Path]:
    return sorted(log_dir.glob("owner.*.json"))


def note_printer(log_dir: Path, pid: int) -> None:
    """Printer `pid` is this session's from now on (it started it, or took it over). A note a printer: of two started
    at one moment one ends at once (uc_log's LogDirLock), and must not take the other one's with it."""
    p = process(pid)
    if p is None:
        return
    with alone(log_dir):
        write_json(log_dir / f"owner.{pid}.json", {"printer": pid,
                   "started": p.started, "owner": roots_of(me())})
    for note in printer_notes(log_dir):
        content = read_json(note)
        of = process(content["printer"]) if isinstance(
            content.get("printer"), int) else None
        if of is None or of.started != content.get("started"):
            note.unlink(missing_ok=True)


def printer_owner(log_dir: Path | None, pid: int) -> Owner | None:
    """Who started printer `pid`: as noted, else (one started by hand) the claude session it still runs under; None
    when neither tells."""
    p = process(pid)
    note = read_json(log_dir / f"owner.{pid}.json") if log_dir else {}
    if p is not None and (note.get("printer"), note.get("started")) == (pid, p.started):
        return owner_in(note)
    above = owner_of(pid)
    return above if above is not None and above.roots[0].kind == "claude" else None


# ---- claims ----------------------------------------------------------------------------------


class Claim(typing.NamedTuple):
    file: Path
    # the probe: uc_log_printer_probe.Where's fields
    where: list[str]
    until: float        # unix seconds
    note: str
    owner: Owner

    @property
    def text(self) -> str:
        return (f"{self.owner.text} until {time.strftime('%Y-%m-%d %H:%M', time.localtime(self.until))}"
                + (f": {self.note}" if self.note else ""))

    def end(self) -> None:
        with alone(self.file.parent):
            self.file.unlink(missing_ok=True)


def claims() -> list[Claim]:
    """The claims that count now; one past its end, or whose owner is gone, is removed."""
    found = []
    for file in sorted(CLAIMS.glob("*.json")):
        content = read_json(file)
        owner = owner_in(content)
        try:
            claim = Claim(file, [str(w) for w in content["where"]], float(content["until"]), str(content["note"]),
                          owner) if owner is not None else None
        except (KeyError, TypeError, ValueError):
            claim = None
        if claim is None or len(claim.where) != 4 or claim.until <= time.time() or not alive(claim.owner):
            file.unlink(missing_ok=True)
            continue
        found.append(claim)
    return found


def write_claim(where: typing.Sequence[str], seconds: float, note: str) -> Claim:
    owner = me()
    # one of an owner for a probe: a second one replaces the first
    for claim in claims():
        if claim.where == list(where) and same(claim.owner, owner):
            claim.end()
    name = "_".join([owner.roots[0].kind, str(owner.roots[0].pid), *where])
    file = CLAIMS / \
        ("".join(c if c.isalnum() or c in "_.-" else "-" for c in name) + ".json")
    claim = Claim(file, list(where), time.time() + seconds, note, owner)
    with alone(CLAIMS):
        write_json(file, {"where": claim.where, "until": claim.until,
                   "note": note, "owner": roots_of(owner)})
    return claim


def join_all(log_dir: Path) -> None:
    """This call belongs to its session's printers of a target and to its claims (`join`)."""
    for note in (*printer_notes(log_dir), *CLAIMS.glob("*.json")):
        join(note)
