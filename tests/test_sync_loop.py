"""What deploy/sync-loop.sh does with the exit codes cairn hands it.

The loop is the only consumer of those codes, and it is the layer where every stamp bug so far
has lived: a build failure suppressing a completed verification, a verify killed partway
stamping itself as done, and most recently a build that merely *reported* something being
logged as `BUILD FAILED` - a marker the runbook defines as the site serving stale content and
points at a full or read-only volume. None of that is reachable from a Python test, because in
every case cairn did exactly what it was asked.

So this runs the real script under /bin/sh with a stubbed `cairn` on PATH. The stub's exit
codes come from the real `cairn exit-codes`, so the test cannot pass by restating a number the
code no longer uses.
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import signal
import subprocess
import threading
from pathlib import Path

import pytest

from cairn.cli import main
from cairn.config import find_root

ROOT = find_root(Path(__file__).resolve().parent)
SYNC_LOOP = ROOT / "deploy" / "sync-loop.sh"
READ_TIMEOUT_SECONDS = 60.0

pytestmark = pytest.mark.skipif(not Path("/bin/sh").exists(), reason="needs a POSIX shell")


def _exit_code_defs() -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        main(["exit-codes"])
    return out.getvalue()


def _run_cycles(
    tmp_path: Path, *, build_rc: int = 0, sync_rc: int = 0, cycles: int = 1, pulls: list[int] | None = None,
    cloned: bool = True,
) -> str:
    """Start the loop, let it finish *cycles* cycles, stop it, and return everything it logged.

    With *pulls*, the repo directory is a git checkout and a stubbed `git` exits with each code
    in turn, then 0 once the list runs out. It is one the loop cloned from REPO_URL unless
    *cloned* is false, in which case it stands for a bind-mounted checkout.
    """
    env = _loop_env(tmp_path, build_rc=build_rc, sync_rc=sync_rc, cycles=cycles, pulls=pulls, cloned=cloned)
    return _watch(env, cycles)


def _loop_env(
    tmp_path: Path, *, build_rc: int = 0, sync_rc: int = 0, cycles: int = 1, pulls: list[int] | None = None,
    cloned: bool = True,
) -> dict[str, str]:
    """A workspace of stubs for the loop to run against, and the environment that points at it."""
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "cairn"
    stub.write_text(
        "#!/bin/sh\n"
        "case \"$1\" in\n"
        f"  exit-codes) cat <<'EOF'\n{_exit_code_defs()}EOF\n"
        "    ;;\n"
        "  validate) exit 0 ;;\n"
        f"  sync) exit {sync_rc} ;;\n"
        f"  build) exit {build_rc} ;;\n"
        "  *) exit 1 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)

    repo = tmp_path / "repo"
    repo.mkdir()
    if pulls is not None:
        (repo / ".git").mkdir()
        queue = tmp_path / "pull-codes"
        queue.write_text("".join(f"{code}\n" for code in pulls), encoding="utf-8")
        git = stub_dir / "git"
        git.write_text(
            "#!/bin/sh\n"
            f"queue='{queue}'\n"
            "code=$(head -n 1 \"$queue\")\n"
            "tail -n +2 \"$queue\" > \"$queue.next\" && mv \"$queue.next\" \"$queue\"\n"
            "exit \"${code:-0}\"\n",
            encoding="utf-8",
        )
        git.chmod(0o755)

    # Built from nothing, not layered over os.environ. The script reads REPO_URL and clones
    # from it when the repo directory has no .git, so a developer with REPO_URL exported would
    # have this test attempt a network clone; SYNC_INTERVAL and VERIFY_INTERVAL would likewise
    # be taken from whatever the shell happened to hold.
    env = {
        "PATH": f"{stub_dir}{os.pathsep}{os.environ['PATH']}",
        "REPO_DIR": str(repo),
        "CAIRN_SITE_DIR": str(tmp_path / "site"),
        "CAIRN_ROUTES_FILE": str(tmp_path / "conf" / "cairn-routes.conf"),
        # Long enough that the process is asleep, not mid-cycle, when it is asked to stop. With
        # several cycles to watch it cannot be, so those sleep for no time at all.
        "SYNC_INTERVAL": "3600" if cycles == 1 else "0",
        "VERIFY_INTERVAL": "3600",
    }
    if pulls is not None and cloned:
        # Never contacted: the checkout already exists, so the loop pulls (the stub) rather
        # than cloning.
        env["REPO_URL"] = "https://example.invalid/cairn-standards.git"
    return env


def _start(env: dict[str, str]) -> subprocess.Popen:
    """The loop in a process group of its own, so `_stop` can take its sleep down with it.

    In a container the loop is PID 1 and its sleep dies with it. Here the sleep outlived every
    test by an hour, holding the test's pipe open, a hundred or more at a time."""
    return subprocess.Popen(
        ["/bin/sh", str(SYNC_LOOP)], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        start_new_session=True,
    )


def _stop(proc: subprocess.Popen) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()  # reap, so no zombie and no ResourceWarning


def _watch(env: dict[str, str], cycles: int) -> str:
    proc = _start(env)
    # Reading a pipe blocks with no timeout of its own, and the cleanup below cannot run while
    # it does, so a script or stub that never reaches its "sleeping" line would hang the whole
    # test run rather than fail it. The watchdog closes the pipe by killing the writer, which
    # ends the read and lets the assertion report what was logged before the hang.
    watchdog = threading.Timer(READ_TIMEOUT_SECONDS, proc.kill)
    watchdog.start()
    lines = []
    completed = 0
    try:
        for line in proc.stdout:
            lines.append(line)
            completed += "sleeping" in line
            if completed == cycles:
                break
        else:
            pytest.fail(
                f"the loop completed {completed} of {cycles} cycle(s) within {READ_TIMEOUT_SECONDS}s:\n"
                f"{''.join(lines)}"
            )
        return "".join(lines)
    finally:
        watchdog.cancel()
        proc.terminate()  # the script traps TERM and exits its wait
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=10)
        _stop(proc)
        proc.stdout.close()


def test_a_build_that_reports_something_is_not_a_failed_build(tmp_path):
    """`cairn build` exits 3 when the site was rendered but a page fell back to its one-line
    summary, having already printed CONTENT UNREADABLE naming the file. The site is current
    and every URL resolves. Reading any non-zero as a failed render sent an operator to check
    the disk over an encoding problem in one markdown file."""
    from cairn.cli import EXIT_ATTENTION

    log = _run_cycles(tmp_path, build_rc=EXIT_ATTENTION)

    assert "BUILD FAILED" not in log, "a degraded page was reported as a render that produced nothing"
    assert "cycle complete" in log


def test_a_build_that_produced_nothing_is_still_reported(tmp_path):
    """The counterpart: the fix above must not have made the marker unreachable."""
    from cairn.cli import EXIT_INCOMPLETE

    log = _run_cycles(tmp_path, build_rc=EXIT_INCOMPLETE)

    assert "BUILD FAILED" in log


def test_a_failed_build_does_not_suppress_the_verify_stamp(tmp_path):
    """Whether the render succeeded says nothing about whether the artifacts were checked, and
    letting it suppress the stamp is how one failure became permanent: every cycle re-verified
    and re-downloaded the whole frozen corpus, indefinitely."""
    from cairn.cli import EXIT_INCOMPLETE

    _run_cycles(tmp_path, build_rc=EXIT_INCOMPLETE)

    stamp = tmp_path / "conf" / ".cairn-last-verify"
    assert stamp.is_file() and stamp.read_text().strip().isdigit()


def test_a_sync_that_did_not_finish_is_not_stamped(tmp_path):
    """Nothing can be concluded about the artifacts a dead run never reached."""
    from cairn.cli import EXIT_INCOMPLETE

    log = _run_cycles(tmp_path, build_rc=0, sync_rc=EXIT_INCOMPLETE)

    assert "cycle FAILED" in log
    assert not (tmp_path / "conf" / ".cairn-last-verify").exists()


def test_a_pass_where_nothing_succeeded_is_not_stamped(tmp_path):
    """cairn exits 5 when every publication a verify pass had to read failed, and this is the
    half of that contract that withholds the stamp. Nothing pinned it, and cairn's side was
    already wrong once: a withdrawn release counted as a success, the run exited 4 instead, and
    a pass that read nothing was stamped and suppressed the next verify for 24 hours."""
    from cairn.cli import EXIT_NOTHING_SUCCEEDED

    log = _run_cycles(tmp_path, sync_rc=EXIT_NOTHING_SUCCEEDED)
    print(log)

    assert "nothing was verified" in log
    assert "cycle FAILED" in log
    assert not (tmp_path / "conf" / ".cairn-last-verify").exists(), "a pass that read nothing was stamped"


def test_an_unfinished_sync_and_a_failed_build_are_both_reported(tmp_path):
    """run_once answers two questions in one value, and a first attempt at that encoded them
    arithmetically: CYCLE_RAN plus the build penalty collided with CYCLE_INCOMPLETE, so an
    unfinished sync was read as a completed one and stamped. Both answers have to survive."""
    from cairn.cli import EXIT_INCOMPLETE

    log = _run_cycles(tmp_path, build_rc=EXIT_INCOMPLETE, sync_rc=EXIT_INCOMPLETE)

    assert "cycle FAILED" in log, "an unfinished sync was reported as a completed cycle"
    assert "BUILD FAILED" in log, "the failed render was lost"
    assert not (tmp_path / "conf" / ".cairn-last-verify").exists(), "an unfinished pass was stamped"


def test_a_cycle_needing_attention_still_stamps_when_the_build_failed(tmp_path):
    """The other combination. Whether the render succeeded says nothing about whether the
    artifacts were checked, so it must not change the stamp in either direction."""
    from cairn.cli import EXIT_ATTENTION, EXIT_INCOMPLETE

    log = _run_cycles(tmp_path, build_rc=EXIT_INCOMPLETE, sync_rc=EXIT_ATTENTION)

    assert "needs attention" in log
    assert "BUILD FAILED" in log
    stamp = tmp_path / "conf" / ".cairn-last-verify"
    assert stamp.is_file(), "a pass that ran end to end was not stamped"


def test_the_build_result_survives_run_once_being_piped(tmp_path):
    """The reason the outcome moved out of a global: reporting it that way worked only because
    run_once happens to be called in the current shell. A pipeline or subshell would discard the
    assignment silently, and BUILD FAILED would simply stop being logged."""
    script = SYNC_LOOP.read_text(encoding="utf-8")
    assert "build_failed=1" not in script.split("run_once() {")[1].split("\n}")[0], (
        "run_once assigns the build outcome to a global instead of returning it"
    )


def test_the_loop_sets_the_umask_before_it_runs_cairn():
    """cairn does not set directory modes at all: nginx being able to traverse the document
    root is delivered by this one line. An earlier version walked each path and widened what it
    found, which produced seven defects across two review rounds - including chmod'ing a
    developer's home directory - because a path's parents do not stop anywhere in particular.

    Checked from here because it is a property of the deployment, not of the code, and nothing
    else would notice it going missing.
    """
    script = SYNC_LOOP.read_text(encoding="utf-8")
    assert "umask 022" in script, "the syncer no longer sets a umask; every URL may answer 403"
    # Against the first cairn *invocation*, not the first mention: the header comment above
    # names several of them, so a textual search matches long before any command runs.
    lines = script.splitlines()
    umask_at = next(i for i, line in enumerate(lines) if line.strip().startswith("umask "))
    runs_at = next(i for i, line in enumerate(lines) if line.strip().startswith("cairn "))
    assert umask_at < runs_at, "the umask must be set before cairn runs"

    dockerfile = (ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8")
    build_step = dockerfile[dockerfile.index("cairn validate"):]
    assert "umask 022" in dockerfile[:dockerfile.index("cairn validate")] or "umask 022" in build_step, (
        "the image build stage bakes a seed snapshot into the runtime image, so it needs the "
        "same umask; without it the baked directories are whatever the builder's umask was"
    )


def test_the_loop_refuses_to_start_against_a_cairn_it_disagrees_with(tmp_path):
    """Under `set -u` a name the script expects but cairn no longer emits aborts at the point
    of use - midway through a cycle, hours after start, reading as a crash."""
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "cairn"
    stub.write_text(
        "#!/bin/sh\n"
        "case \"$1\" in\n"
        "  exit-codes) echo SYNC_RC_ATTENTION=3; echo SYNC_RC_FAILED=4; echo SYNC_RC_NOTHING_SUCCEEDED=5 ;;\n"
        "  *) exit 0 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)

    result = subprocess.run(
        ["/bin/sh", str(SYNC_LOOP)],
        env={"PATH": f"{stub_dir}{os.pathsep}{os.environ['PATH']}", "REPO_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 1
    assert "BUILD_RC_ATTENTION" in result.stdout


def _stale_lines(log: str) -> list[str]:
    return [line for line in log.splitlines() if "REPOSITORY STALE" in line]


def test_a_single_failed_pull_is_logged_without_the_marker(tmp_path):
    """One network blip leaves a checkout that is still correct, and is not worth waking anyone."""
    log = _run_cycles(tmp_path, pulls=[1])

    assert "git pull failed; using existing checkout" in log
    assert not _stale_lines(log), log


def test_pulls_failing_cycle_after_cycle_are_reported(tmp_path):
    """The loop logged each failure and carried on, so a revoked deploy key or a rewritten
    upstream left the site frozen at an old registry for good with nothing alert-worthy said."""
    log = _run_cycles(tmp_path, cycles=4, pulls=[1, 1, 1, 1])
    print(log)

    stale = _stale_lines(log)
    assert len(stale) == 2, f"expected the marker on the third and fourth failures, got {stale}"
    assert "failed 3 cycles in a row" in stale[0]


def test_a_successful_pull_resets_the_count(tmp_path):
    log = _run_cycles(tmp_path, cycles=5, pulls=[1, 1, 0, 1, 1])
    print(log)

    assert log.count("git pull failed") == 4
    assert not _stale_lines(log), "failures either side of a good pull were added together"


def test_a_bind_mounted_checkout_is_never_pulled(tmp_path):
    """The host keeps a bind-mounted checkout current, and mounts it read-only or as another
    user, so a pull from here always failed and raised REPOSITORY STALE after three cycles."""
    log = _run_cycles(tmp_path, cycles=4, pulls=[1, 1, 1, 1], cloned=False)
    print(log)

    assert "git pull" not in log
    assert not _stale_lines(log), log
    assert (tmp_path / "pull-codes").read_text().split() == ["1", "1", "1", "1"], "git was run"


def test_the_count_survives_a_restart(tmp_path):
    """A container restart must not quietly start the count again."""
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    _run_cycles(first, cycles=2, pulls=[1, 1])
    counter = first / "conf" / ".cairn-pull-failures"
    assert counter.read_text().strip() == "2"

    # A new container on the same persistent conf volume: everything else starts afresh.
    second.mkdir()
    (second / "conf").mkdir()
    (second / "conf" / ".cairn-pull-failures").write_text(counter.read_text())
    log = _run_cycles(second, pulls=[1])

    assert _stale_lines(log), log


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write to any directory, so nothing is refused")
@pytest.mark.parametrize("volume", ["site", "conf"])
def test_a_volume_the_loop_cannot_write_is_named_with_the_fix(tmp_path, volume):
    """The syncer stopped running as root, so volumes a root syncer wrote are not its own until
    they are handed over. Without this every step failed with a PermissionError traceback that
    said nothing about ownership, once a cycle, indefinitely."""
    locked = tmp_path / volume
    locked.mkdir()
    locked.chmod(0o555)
    try:
        log = _run_cycles(tmp_path)
    finally:
        locked.chmod(0o755)
    print(log)

    refused = [line for line in log.splitlines() if "VOLUME NOT WRITABLE" in line]
    assert refused and str(locked) in refused[0], log
    assert f"runs as uid {os.geteuid()}" in refused[0]
    assert "cycle complete" not in log, "the cycle carried on into a sync that could only fail"


def test_a_stop_while_the_sleep_starts_is_not_slept_through(tmp_path):
    """A TERM that landed between the last check of `running` and `wait` ran its trap first, so
    `wait` then sat out the whole interval: `docker stop` waited for its SIGKILL, and tests
    paid 10s each time the race was hit. A stubbed `date` sends the TERM from inside the
    "sleeping" log line itself, which is that window, every time."""
    calibration = tmp_path / "calibration"
    calibration.mkdir()
    logged = _run_cycles(calibration).splitlines()
    sleeping_call = next(i for i, line in enumerate(logged, start=1) if "sleeping" in line)

    run = tmp_path / "run"
    run.mkdir()
    env = _loop_env(run)
    calls = run / "date-calls"
    stub = run / "bin" / "date"
    # Only the calls log() makes count: the loop also asks `date +%s` for the verify stamp.
    stub.write_text(
        "#!/bin/sh\n"
        'if [ "$*" = "-u +%FT%TZ" ]; then\n'
        f"  echo x >> '{calls}'\n"
        f'  [ "$(wc -l < \'{calls}\')" -eq {sleeping_call} ] && kill -TERM "$PPID"\n'
        "fi\n"
        f'exec {shutil.which("date")} "$@"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)

    proc = _start(env)
    try:
        # The loop's exit, not the end of its output: the sleep it started still holds the pipe.
        proc.wait(timeout=10)
        exited = True
    except subprocess.TimeoutExpired:
        exited = False
    _stop(proc)
    out = proc.stdout.read()
    proc.stdout.close()
    print(out)
    assert exited, f"the loop slept through a stop requested as its sleep began:\n{out}"
    lines = out.splitlines()
    assert any("sleeping" in line for line in lines) and "stopping" in out, "the TERM did not land where intended"
    assert lines[-1].endswith("exited cleanly"), out
