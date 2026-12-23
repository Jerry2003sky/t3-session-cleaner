"""Run the complete unittest suite under each interpreter, sharing a process limit."""

import argparse
import contextlib
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent


def test_ids(suite):
    for case in suite:
        if isinstance(case, unittest.TestSuite):
            yield from test_ids(case)
        else:
            yield case.id()


def discover():
    # Imports can depend on the interpreter. Keep discovery stdout machine-readable.
    loader = unittest.TestLoader()
    with contextlib.redirect_stdout(sys.stderr):
        names = sorted(test_ids(loader.discover(".")))
    if loader.errors:
        sys.exit("\n".join(loader.errors))
    print(json.dumps(names))


def commands(pythons, jobs):
    per_python, extra = divmod(jobs, len(pythons))
    for index, python in enumerate(pythons):
        cmd = [python, "-c", "from run_parallel import discover; discover()"]
        names = json.loads(subprocess.check_output(cmd, cwd=HERE))
        if not names or len(set(names)) != len(names):
            sys.exit(f"{python}: empty or duplicate test IDs")
        count = min(len(names), max(1, per_python + (index < extra)))
        groups = [names[i::count] for i in range(count)]
        if sorted(name for group in groups for name in group) != names:
            sys.exit(f"{python}: incomplete test partition")
        print(f"{python}: {len(names)} tests in {count} groups", flush=True)
        for group in groups:
            yield [python, "-m", "unittest", "-v", *group]


def run(cmds, jobs):
    failed = False
    running = {}
    with contextlib.ExitStack() as stack:
        # Workers killed on interrupt cannot clean up their own fixtures.
        root = stack.enter_context(tempfile.TemporaryDirectory(prefix="t3sc-"))
        env = {**os.environ, "TMPDIR": root}
        try:
            while cmds or running:
                while cmds and len(running) < jobs:
                    cmd = cmds.pop(0)
                    log = stack.enter_context(tempfile.TemporaryFile())
                    proc = subprocess.Popen(cmd, cwd=HERE, stdout=log, stderr=subprocess.STDOUT,
                                            env=env, start_new_session=True)
                    running[proc] = cmd, log
                for proc in list(running):
                    if proc.poll() is None:
                        continue
                    cmd, log = running.pop(proc)
                    if proc.returncode:
                        failed = True
                        log.seek(0)
                        print(log.read().decode(errors="replace"), file=sys.stderr)
                        print(f"Reproduce: cd {shlex.quote(str(HERE))} && {shlex.join(cmd)}", file=sys.stderr)
                    log.close()
                if running:
                    time.sleep(0.02)
        finally:
            for proc in running:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
            for proc in running:
                proc.wait()
    return failed


def main():
    # Background shells can pass down SIG_IGN, causing interrupt tests to time out.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pythons", nargs="*", default=[sys.executable])
    parser.add_argument("-j", type=int, default=max(1, (os.cpu_count() or 1) // 2),
                        help="total worker limit (default: half the CPUs)")
    args = parser.parse_args()
    if args.j < 1:
        parser.error("-j must be positive")
    start = time.monotonic()
    try:
        failed = run(list(commands(args.pythons, args.j)), args.j)
    except KeyboardInterrupt:
        return 130
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"{'FAILED' if failed else 'OK'} in {time.monotonic() - start:.2f}s")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
