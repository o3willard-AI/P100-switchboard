"""P100 Switchboard CLI — the primary interface.

Spec: docs/planning/generalize-spec-decomposition.md section 1.2.

    switchboard list           one line per model
    switchboard status         current model, health, per-model status
    switchboard switch <id>    stop the current model, start <id>, wait for it

Plain text only — one record per line, no colours, no TUI — so a shell script can
read it. This module holds no switching logic of its own: it drives the
`ModelManager` and `load_registry` from `app.py`, so the CLI and the HTTP API
cannot drift apart.

Exit codes (stable — branch on these, they are part of the interface):

    0  the switch succeeded (including "already current": nothing to do is
       success)
    1  unknown model id, a switch already in progress, or a failure this CLI
       does not recognise (a failure never reads as success)
    2  the previous model would not free its port, or its VRAM did not fall
       back to idle
    3  the target did not become healthy within its load_timeout_s
    4  usage error — deliberately NOT 2, so a typo in a script cannot be
       mistaken for "port busy"

Columns are padded and `name` is free text that may contain spaces: the model id
is always the first field.
"""

import argparse
import itertools
import pathlib
import re
import socket
import sys
import time

from app import ModelManager, load_registry

EXIT_OK = 0
EXIT_UNKNOWN = 1
EXIT_BUSY = 2
EXIT_TIMEOUT = 3
EXIT_USAGE = 4


class UsageError(Exception):
    """A usage mistake. Reported as EXIT_USAGE, never as EXIT_BUSY."""


class _Parser(argparse.ArgumentParser):
    """argparse's own usage errors exit with 2 — which means "port busy" here."""

    def error(self, message):
        raise UsageError(f"{self.prog}: {message}")


def build_parser():
    parser = _Parser(
        prog="switchboard",
        description="Switch which model the inference box is serving.",
    )
    sub = parser.add_subparsers(dest="command", metavar="{list,status,switch}")
    sub.add_parser(
        "list",
        help="one line per model: id name kind port running|stopped",
        description=(
            "One line per model: id name kind port running|stopped. "
            "'running' means the current model answers its health check; a "
            "current model that is still loading is reported as stopped here - "
            "use 'status' for the exact state."
        ),
    )
    sub.add_parser(
        "status",
        help="current model, health and per-model status",
        description="The /api/status payload as plain text.",
    )
    switch = sub.add_parser(
        "switch",
        help="stop the current model and start <id>",
        description=(
            "Stops every other model, starts <id> and blocks until it is healthy "
            "or its load_timeout_s elapses, then prints the resulting status."
        ),
    )
    switch.add_argument("model_id", metavar="<id>", help="the model id to switch to")
    return parser


def exit_code_for(result):
    """Map a ModelManager.switch() result onto the documented exit codes.

    The mapping follows the manager's own error strings; a failure that is not
    recognised still exits non-zero (1), and never borrows the busy/timeout
    codes, so a script cannot be told the wrong story about what happened.
    """
    if result.get("success"):
        return EXIT_OK
    error = str(result.get("error") or "")
    if error.startswith("unknown model:"):
        return EXIT_UNKNOWN
    if error.startswith("could not free port") or error.startswith("VRAM did not free in time"):
        return EXIT_BUSY
    if error.endswith("did not become healthy in time"):
        return EXIT_TIMEOUT
    # "switch already in progress" — a transient failure, per the spec.
    return EXIT_UNKNOWN


BUSY_HINTS = {
    # The manager stops a process-group model by signalling the process group it
    # started, and since launch records persist (procs.json) a fresh process - and
    # every CLI invocation is one - CAN stop a group another process started. So a
    # process-group model still on its port after stop() has two causes, and they
    # want different next steps:
    #   tracked:   we signalled the recorded group and it did not go away
    #   untracked: nothing was recorded, so this switchboard never started it (a
    #              launch from before tracking, or one made by hand)
    "process-group": (
        "hint: {model} is still listening on {port} after the process group we "
        "recorded for it (pid {pid}) was signalled. Check {log}; if it will not "
        "exit, stop it by hand - `kill -TERM -{pid}` - and switch again."
    ),
    "process-group-untracked": (
        "hint: {model} is still listening on {port} and nothing is recorded for "
        "it in {procs}, so this switchboard did not start it (a launch from before "
        "tracking existed, or one made by hand). Stop it once by hand - send SIGTERM "
        "to the process group it runs in (see {log}) - then switch: the next start "
        "is recorded and later invocations can stop it themselves."
    ),
    "systemd": (
        "hint: {model} is still listening on {port}; stop its systemd unit first "
        "({stop_cmd})."
    ),
}


def busy_hint(error, models, state_dir=None, tracked=None):
    """A next step for a port that will not free, or None.

    `tracked` is the manager's launch record ({model_id: pid}); None means the
    caller did not say, and the recorded-group wording is used.
    """

    match = re.match(r"could not free port (\d+)", str(error))
    if not match:
        return None
    port = match.group(1)
    model_id = next(
        (mid for mid, spec in models.items() if str(spec.get("port")) == port), None
    )
    spec = models.get(model_id, {})
    kind = spec.get("kind")
    pid = None
    if kind == "process-group" and tracked is not None:
        pid = tracked.get(model_id)
        if pid is None:
            kind = "process-group-untracked"
    template = BUSY_HINTS.get(kind)
    if not template:
        return None
    # The log path is the manager's runtime root, not a hardcoded default: a
    # config that moves state_root moves the log with it.
    root = pathlib.Path(state_dir) if state_dir else pathlib.Path("~/.switchboard")
    return template.format(
        model=model_id, port=port, pid=pid, procs=f"{root}/procs.json",
        log=f"{root}/{model_id}.log",
        stop_cmd=" ".join(spec.get("stop") or ["its unit"]),
    )


def _list_state(entry):
    """`list` is the concise view: running, or stopped."""
    return "running" if entry.get("status") == "running" else "stopped"


def _rows(payload, models, state_of):
    """`id  name  kind  port  state` — the one renderer list and status share."""
    rows = []
    for model_id, entry in payload.get("models", {}).items():
        spec = models.get(model_id, {})
        rows.append([
            str(model_id),
            str(entry.get("name", "")),
            str(spec.get("kind", "")),
            str(entry.get("port", spec.get("port", ""))),
            state_of(entry),
        ])
    widths = [max(len(row[i]) for row in rows) for i in range(4)] if rows else [0] * 4
    return [
        "  ".join([row[i].ljust(widths[i]) for i in range(4)] + [row[4]]).rstrip()
        for row in rows
    ]


def render_list(payload, models):
    """Lines for `switchboard list`."""
    return _rows(payload, models, _list_state)


def connect_line(payload, models=None):
    """What a client needs to use the current model: endpoint + API model name.

    `switching:` was dropped from this output: `switchboard switch` blocks for
    the whole load, so nobody reads mid-switch state from a second terminal, and
    the operator wants the endpoint far more than the transition.
    """
    current = payload.get("current")
    entry = (payload.get("models") or {}).get(current) if current else None
    if not entry or entry.get("status") != "running":
        # Nothing running, or the current model has not passed health yet.
        return "connect: none"
    # The model binds 0.0.0.0 and is used over the LAN, so the host is the box
    # this CLI runs on, not localhost.
    host = socket.gethostname() or "localhost"
    api_name = entry.get("model") or (models or {}).get(current, {}).get("model") or current
    return (f"connect: http://{host}:{entry.get('port')}/v1/chat/completions"
            f" (model: {api_name})")


def _clock_text(seconds):
    """`mm:ss` — minutes are not capped: a long load reads 07:31, not 00:31."""
    total = int(seconds)
    return f"{total // 60:02d}:{total % 60:02d}"


class Spinner:
    """A one-line work indicator on stderr, for a wait that prints nothing.

    Writes a rotating frame plus `label ... mm:ss` and redraws at most every
    `interval` seconds. Writes NOTHING when the stream is not a TTY: a script
    that pipes this CLI must see one clean record per line on stdout and stderr
    alike, with no spinner frames or cursor control in either.

    `tick()` is what the manager's blocking waits call, so the frames keep coming
    through the health poll (the long phase of a load, 2-5 min); `finish()`
    clears the line so whatever prints next starts clean.
    """

    FRAMES = "|/-\\"

    def __init__(self, label, stream=None, interval=0.5, clock=time.monotonic):
        self.label = label
        self.stream = sys.stderr if stream is None else stream
        self.interval = interval
        self.clock = clock
        self.frames = itertools.cycle(self.FRAMES)
        self.started = clock()
        self._last = None
        isatty = getattr(self.stream, "isatty", None)
        self.enabled = bool(isatty()) if callable(isatty) else False
        self.tick(force=True)

    def _draw(self):
        self.stream.write("\r\x1b[K%s %s ... %s"
                          % (next(self.frames), self.label,
                             _clock_text(self.clock() - self.started)))
        self.stream.flush()
        # A completed line is what a TTY log ends up with when the run dies
        # mid-load; keep the carriage return as the only thing pending.

    def tick(self, force=False):
        """Draw the next frame if it is due. Cheap; call it on every poll."""
        if not self.enabled:
            return False
        now = self.clock()
        if not force and self._last is not None and now - self._last < self.interval:
            return False
        self._last = now
        self._draw()
        return True

    def finish(self):
        """Clear the indicator line. Nothing is written when it is disabled."""
        if self.enabled:
            self.stream.write("\r\x1b[K")
            self.stream.flush()


def render_status(payload, models):
    """Lines for `switchboard status` / the tail of a successful switch."""
    lines = [
        f"current: {payload.get('current') or 'none'}",
        f"health: {payload.get('health') or 'none'}",
        connect_line(payload, models),
    ]
    if payload.get("stale_current"):
        # state.json names a model the registry no longer defines
        lines.append(f"stale_current: {payload['stale_current']}")
    lines += _rows(payload, models, lambda entry: str(entry.get("status", "")))
    return lines


def default_manager():
    """The manager the command uses for real — the same registry the app loads."""
    return ModelManager(models=load_registry()["models"])


def main(argv=None, manager=None):
    """Run the CLI and return the process exit code (never calls sys.exit).

    `manager` is injectable so the tests can drive a fake manager; when it is
    omitted the real one is built from models.yaml.
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except UsageError as exc:
        print(f"{exc}\nrun 'switchboard --help' for usage", file=sys.stderr)
        return EXIT_USAGE
    except SystemExit as exc:  # --help / --version print and leave with their code
        return int(exc.code or 0)

    if args.command is None:
        parser.print_help(sys.stderr)
        return EXIT_USAGE

    manager = manager if manager is not None else default_manager()

    if args.command == "list":
        print("\n".join(render_list(manager.status(), manager.models)))
        return EXIT_OK
    if args.command == "status":
        print("\n".join(render_status(manager.status(), manager.models)))
        return EXIT_OK

    # The wait is minutes long and prints nothing of its own, so the operator
    # gets a spinner: attached here, for `switch` only - `list` and `status`
    # return immediately and must stay one clean record per line.
    spin = Spinner(f"switching to {args.model_id}")
    manager.tick_fn = spin.tick
    try:
        result = manager.switch(args.model_id)
    finally:
        spin.finish()
    if not result.get("success"):
        code = exit_code_for(result)
        print(str(result.get("error") or "switch failed"), file=sys.stderr)
        if code == EXIT_BUSY:
            procs = getattr(manager, "procs", None)
            tracked = procs.load() if procs is not None else None
            hint = busy_hint(result.get("error"), manager.models,
                             getattr(manager, "state_dir", None),
                             tracked=tracked)
            if hint:
                print(hint, file=sys.stderr)
        return code
    print("\n".join(render_status(manager.status(), manager.models)))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
