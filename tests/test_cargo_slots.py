import fcntl
import importlib.machinery
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "cargo-slots")
TIMEOUT = 20

# Prints what it was given, then optionally nests or blocks until $GATE exists.
FAKE_CARGO = """#!/bin/sh
# bash discards a SIGINT that its foreground child did not also die from.
trap 'trap - INT; kill -INT $$' INT
echo "args=$* held=${CARGO_SLOT_HELD-unset} jobs=${CARGO_BUILD_JOBS-unset}"
if [ -n "$NEST" ]; then
    NEST= "$NEST" build --nested || exit
fi
if [ -n "$GATE" ]; then
    : > "$GATE.started.$PPID"
    while [ ! -e "$GATE" ]; do sleep 0.05; done
fi
exit "${FAKE_EXIT:-0}"
"""


def until(condition):
    deadline = time.monotonic() + TIMEOUT
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        time.sleep(0.01)


class CargoSlotsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = os.path.realpath(tmp.name)
        self.real = os.path.join(self.home, ".cargo/bin/cargo")
        self.shim = os.path.join(self.home, "bin/cargo")
        self.state = os.path.join(self.home, ".cache/cargo-slots")
        self.waiting = os.path.join(self.state, "waiting")
        os.makedirs(os.path.dirname(self.real))
        os.makedirs(os.path.dirname(self.shim))
        with open(self.real, "w") as f:
            f.write(FAKE_CARGO)
        os.chmod(self.real, 0o755)
        os.symlink(SCRIPT, self.shim)

    def popen(self, *args, shim=None, ignore=None, **env):
        env = dict({"HOME": self.home, "PATH": os.environ["PATH"]}, **env)

        def preexec():  # do not depend on what the test runner itself ignores
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                signal.signal(sig, signal.SIG_IGN if sig == ignore else signal.SIG_DFL)

        p = subprocess.Popen([shim or self.shim] + list(args), env=env, cwd=self.home,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             encoding="utf-8", preexec_fn=preexec)
        self.addCleanup(p.communicate)
        self.addCleanup(p.kill)
        return p

    def cargo(self, *args, **env):
        """Run the shim to completion; return (returncode, stdout, stderr)."""
        p = self.popen(*args, **env)
        out, err = p.communicate(timeout=TIMEOUT)
        return p.returncode, out, err

    def status(self, **env):
        rc, out, err = self.cargo(shim=SCRIPT, **env)
        self.assertEqual((rc, err), (0, ""))
        return out

    def hold(self, name="gate", *args, **env):
        """Start a build that keeps its slot until release(name)."""
        gate = os.path.join(self.home, name)
        p = self.popen(*(args or ("build",)), GATE=gate, **env)
        self.addCleanup(self.release, name)  # before popen's own cleanups
        until(lambda: os.path.exists("%s.started.%d" % (gate, p.pid)))
        return p

    def release(self, name="gate"):
        open(os.path.join(self.home, name), "w").close()

    def queue(self, **env):
        """Start a build that has to wait, and return once it is published."""
        p = self.popen("check", **env)
        until(lambda: os.path.exists(self.wait_file(p)))
        return p

    def wait_file(self, p):
        return os.path.join(self.waiting, "%d.json" % p.pid)

    def fake_waiter(self, pid, waiting_since, slots=1):
        """Publish a locked waiter file and return (close_fn, path)."""
        os.makedirs(self.waiting, exist_ok=True)
        path = os.path.join(self.waiting, "%d.json" % pid)
        record = {"pid": pid, "cwd": self.home, "cmd": "cargo check",
                  "start": waiting_since, "label": "",
                  "waiting_since": waiting_since}
        if slots is not None:
            record["slots"] = slots
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o644)
        open_fd = [fd]

        def close():
            if open_fd:
                os.close(open_fd.pop())

        self.addCleanup(close)
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.write(fd, json.dumps(record).encode())
        return close, path

    def load(self):
        """Import the script as a module bound to this test's state directory."""
        loader = importlib.machinery.SourceFileLoader("cargo_slots", SCRIPT)
        spec = importlib.util.spec_from_loader("cargo_slots", loader)
        module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(os.environ, {"CARGO_SLOT_DIR": self.state}), \
                mock.patch.object(sys, "dont_write_bytecode", True):
            loader.exec_module(module)
        return module

    # Interception

    def test_non_compiling_commands_pass_through(self):
        for args in (["fmt"], ["metadata"], ["--version"], [],
                     ["+nightly", "--config", "foo=bar", "fmt"]):
            with self.subTest(args=args):
                self.assertEqual(self.cargo(*args), (
                    0, "args=%s held=unset jobs=unset\n" % " ".join(args), ""))
        self.assertFalse(os.path.exists(self.state))

    def test_compiling_commands_take_a_slot(self):
        for args in (["build"], ["+nightly", "-Z", "unstable-options", "check"],
                     ["-C", "dir", "test"], ["d"], ["rustc"]):
            with self.subTest(args=args):
                self.assertEqual(self.cargo(*args), (
                    0, "args=%s held=1 jobs=2\n" % " ".join(args), ""))
                with open(os.path.join(self.state, "slot1.lock")) as f:
                    self.assertEqual(json.load(f)["cmd"], "cargo " + " ".join(args))

    def test_exit_code_is_propagated(self):
        self.assertEqual(self.cargo("build", FAKE_EXIT="101")[0], 101)

    def test_disable_bypasses_the_shim(self):
        _, out, _ = self.cargo("build", CARGO_SLOT_DISABLE="1")
        self.assertEqual(out, "args=build held=unset jobs=unset\n")
        self.assertFalse(os.path.exists(self.state))

    def test_nested_cargo_does_not_deadlock(self):
        rc, out, err = self.cargo("build", CARGO_SLOTS="1", NEST=self.shim)
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(out, "args=build held=1 jobs=2\n"
                              "args=build --nested held=1 jobs=2\n")

    def test_jobs(self):
        for env, jobs in (({}, "2"),
                          ({"CARGO_SLOT_JOBS": "3"}, "3"),
                          ({"CARGO_SLOT_JOBS": ""}, "unset"),
                          ({"CARGO_BUILD_JOBS": "7"}, "7"),
                          ({"CARGO_BUILD_JOBS": "7", "CARGO_SLOT_JOBS": "3"}, "7")):
            with self.subTest(env=env):
                _, out, _ = self.cargo("build", **env)
                self.assertEqual(out, "args=build held=1 jobs=%s\n" % jobs)

    # Queueing

    def test_third_build_queues_until_a_slot_frees(self):
        self.hold("a")
        self.hold("b")
        third = self.queue(CARGO_SLOT_REPORT_EVERY="0.5")
        busy = r"2/2 busy — slot1: \S+ cargo build since \d\d:\d\d; slot2: .*\n"
        first = third.stderr.readline()
        self.assertRegex(first, r"^\[build-slot\] waiting: " + busy)
        self.assertRegex(third.stderr.readline(),
                         r"^\[build-slot\] waiting \(\d+s\): " + busy)
        self.assertIsNone(third.poll())
        self.release("b")
        out, err = third.communicate(timeout=TIMEOUT)
        self.assertRegex(err, r"\[build-slot\] acquired slot2 after \d+s\n$")
        self.assertEqual((third.returncode, out), (0, "args=check held=1 jobs=2\n"))
        self.assertEqual(os.listdir(self.waiting), [])

    def test_waiters_acquire_in_fifo_order(self):
        self.hold("init", CARGO_SLOTS="1")
        waiters = []
        for i in range(3):
            name = "g%d" % i
            gate = os.path.join(self.home, name)
            p = self.popen("check", CARGO_SLOTS="1", GATE=gate)
            self.addCleanup(self.release, name)  # before popen's own cleanups
            until(lambda proc=p: os.path.exists(self.wait_file(proc)))
            waiters.append((name, gate, p))
        self.release("init")
        for idx, (name, gate, p) in enumerate(waiters):
            until(lambda g=gate, proc=p: os.path.exists("%s.started.%d" % (g, proc.pid)))
            for _later_name, later_gate, later_p in waiters[idx + 1:]:
                self.assertFalse(
                    os.path.exists("%s.started.%d" % (later_gate, later_p.pid)))
            self.release(name)
        for _name, _gate, p in waiters:
            p.communicate(timeout=TIMEOUT)
            self.assertEqual(p.returncode, 0)
        self.assertEqual(os.listdir(self.waiting), [])

    def test_later_waiter_polling_first_yields_to_earlier_waiter(self):
        module = self.load()
        os.makedirs(self.waiting, exist_ok=True)
        self.fake_waiter(1001, 100.0, slots=1)
        self.fake_waiter(1002, 200.0, slots=1)
        fd1 = os.open(module.slot_path(1), os.O_RDWR | os.O_CREAT, 0o644)
        self.addCleanup(os.close, fd1)
        # Force the later waiter to poll first while slot1 is free.
        self.assertIsNone(module.try_slots([fd1], ["check"], (200.0, 1002)))
        got = module.try_slots([fd1], ["check"], (100.0, 1001))
        self.assertEqual(got, (1, fd1))

    def test_two_slots_free_simultaneously_serve_first_two_waiters(self):
        module = self.load()
        os.makedirs(self.waiting, exist_ok=True)
        self.fake_waiter(1001, 100.0, slots=2)
        self.fake_waiter(1002, 200.0, slots=2)
        self.fake_waiter(1003, 300.0, slots=2)
        fds = [os.open(module.slot_path(n), os.O_RDWR | os.O_CREAT, 0o644)
               for n in (1, 2)]
        for fd in fds:
            self.addCleanup(os.close, fd)
        # Third waiter cannot take either free slot while two earlier waiters exist.
        self.assertIsNone(module.try_slots(fds, ["check"], (300.0, 1003)))
        # Second waiter polling before first immediately gets slot2, leaving slot1 for first.
        got2 = module.try_slots(fds, ["check"], (200.0, 1002))
        self.assertEqual(got2, (2, fds[1]))
        # Third waiter still yields slot1 to the first waiter.
        fds_other = [os.open(module.slot_path(n), os.O_RDWR | os.O_CREAT, 0o644)
                     for n in (1, 2)]
        for fd in fds_other:
            self.addCleanup(os.close, fd)
        self.assertIsNone(module.try_slots(fds_other, ["check"], (300.0, 1003)))
        # First waiter takes the reserved slot1.
        got1 = module.try_slots(fds_other, ["check"], (100.0, 1001))
        self.assertEqual(got1, (1, fds_other[0]))

    def test_claimed_waiter_unlinks_its_file_inside_try_slots(self):
        module = self.load()
        os.makedirs(self.waiting, exist_ok=True)
        _close, head_path = self.fake_waiter(1001, 100.0, slots=2)
        fds = [os.open(module.slot_path(n), os.O_RDWR | os.O_CREAT, 0o644)
               for n in (1, 2)]
        for fd in fds:
            self.addCleanup(os.close, fd)
        got = module.try_slots(fds, ["check"], (100.0, 1001), wait_file=head_path)
        self.assertEqual(got, (1, fds[0]))
        self.assertFalse(os.path.exists(head_path))

    def test_fail_fast_and_status_do_not_block_on_held_queue_lock(self):
        os.makedirs(self.waiting, exist_ok=True)
        qfd = os.open(os.path.join(self.state, "queue.lock"),
                      os.O_RDWR | os.O_CREAT, 0o644)
        self.addCleanup(os.close, qfd)
        fcntl.flock(qfd, fcntl.LOCK_EX)
        rc, out, err = self.cargo("build", CARGO_SLOTS="1", CARGO_SLOT_WAIT="0")
        self.assertEqual((rc, out), (75, ""))
        self.assertEqual(err, "[build-slot] waiting: 0/1 busy — slot1: reserved\n")
        self.assertEqual(self.status(CARGO_SLOTS="1"), "slot1: free\nwaiting: none\n")

    def test_fresh_arrival_serializes_behind_publication(self):
        os.makedirs(self.waiting, exist_ok=True)
        qfd = os.open(os.path.join(self.state, "queue.lock"),
                      os.O_RDWR | os.O_CREAT, 0o644)
        qopen = [qfd]
        self.addCleanup(lambda: os.close(qopen.pop()) if qopen else None)
        fcntl.flock(qfd, fcntl.LOCK_EX)
        # Blocking arrival waits on queue.lock; publish a waiter before releasing it.
        arrival = self.popen("build", CARGO_SLOTS="1")
        until(lambda: os.path.exists(os.path.join(self.state, "slot1.lock")))
        close_head, _ = self.fake_waiter(999998, time.time(), slots=1)
        os.close(qopen.pop())
        until(lambda: os.path.exists(self.wait_file(arrival)))
        self.assertIsNone(arrival.poll())
        close_head()
        out, _ = arrival.communicate(timeout=TIMEOUT)
        self.assertEqual((arrival.returncode, out), (0, "args=build held=1 jobs=2\n"))

    def test_new_arrival_does_not_cut_ahead_of_waiter(self):
        close_head, head_path = self.fake_waiter(999999, time.time() - 10, slots=1)
        # slot1 is free, yet a fail-fast arrival must yield and report slot1 as reserved.
        rc, out, err = self.cargo("build", CARGO_SLOTS="1", CARGO_SLOT_WAIT="0")
        self.assertEqual((rc, out), (75, ""))
        self.assertEqual(err, "[build-slot] waiting: 0/1 busy — slot1: reserved\n")
        # A queueing arrival stays queued across a full polling cycle while head holds its lock.
        late = self.queue(CARGO_SLOTS="1", CARGO_SLOT_REPORT_EVERY="0.5")
        first = late.stderr.readline()
        second = late.stderr.readline()
        self.assertEqual(first, "[build-slot] waiting: 0/1 busy — slot1: reserved\n")
        self.assertRegex(second, r"^\[build-slot\] waiting \(\d+s\): 0/1 busy — slot1: reserved\n$")
        self.assertIsNone(late.poll())
        close_head()
        out, err = late.communicate(timeout=TIMEOUT)
        self.assertEqual((late.returncode, out), (0, "args=check held=1 jobs=2\n"))
        self.assertRegex(err, r"\[build-slot\] acquired slot1 after \d+s\n$")
        self.assertFalse(os.path.exists(head_path))
        self.assertEqual(os.listdir(self.waiting), [])

    def test_dead_head_waiter_does_not_block_queue(self):
        self.hold("init", CARGO_SLOTS="1")
        head = self.queue(CARGO_SLOTS="1")
        second = self.queue(CARGO_SLOTS="1")
        head.kill()
        self.assertEqual(head.wait(TIMEOUT), -signal.SIGKILL)
        self.release("init")
        out, _ = second.communicate(timeout=TIMEOUT)
        self.assertEqual((second.returncode, out), (0, "args=check held=1 jobs=2\n"))
        self.assertEqual(os.listdir(self.waiting), [])

    def test_reap_does_not_unlink_unreadable_waiter_file(self):
        module = self.load()
        os.makedirs(self.waiting, exist_ok=True)
        path = os.path.join(self.waiting, "424242.json")
        open(path, "w").close()
        with mock.patch.object(module.os, "open", side_effect=PermissionError):
            self.assertEqual(module.live_waiters(), [])
        self.assertTrue(os.path.exists(path))

    def test_malformed_and_unrelated_files_are_handled_safely(self):
        os.makedirs(self.waiting, exist_ok=True)
        notes = os.path.join(self.waiting, "notes.txt")
        open(notes, "w").close()
        fifo_path = os.path.join(self.waiting, "900099.json")
        os.mkfifo(fifo_path)
        samples = [
            ("900001.json", b'["oops"]'),
            ("900002.json", b'{"waiting_since": "bad", "pid": 900002}'),
            ("900003.json", b'{"waiting_since": NaN, "pid": 900003}'),
            ("900004.json", b'{'),
            ("900005.json", ('{"waiting_since": %s, "pid": 900005}' % ("9" * 310)).encode()),
            ("900006.json", b"[" * 2000 + b"]" * 2000),
        ]
        for name, data in samples:
            fd = os.open(os.path.join(self.waiting, name),
                         os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o644)
            self.addCleanup(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX)
            os.write(fd, data)
        rc, out, err = self.cargo("build", CARGO_SLOTS="1")
        self.assertEqual((rc, out, err), (0, "args=build held=1 jobs=2\n", ""))
        self.assertEqual(self.status(CARGO_SLOTS="1"), "slot1: free\nwaiting: none\n")
        self.assertTrue(os.path.exists(notes))
        self.assertTrue(os.path.exists(fifo_path))

    def test_mixed_slot_counts_do_not_block_higher_slot(self):
        # An earlier waiter with CARGO_SLOTS=1 reserves slot1, not slot2.
        self.fake_waiter(999991, time.time() - 10, slots=1)
        # Hold slot2 while leaving slot1 free: a CARGO_SLOTS=2 arrival must not steal slot1.
        os.makedirs(self.state, exist_ok=True)
        slot2 = os.open(os.path.join(self.state, "slot2.lock"),
                        os.O_RDWR | os.O_CREAT, 0o644)
        self.addCleanup(os.close, slot2)
        fcntl.flock(slot2, fcntl.LOCK_EX)
        rc, _, err = self.cargo("build", CARGO_SLOTS="2", CARGO_SLOT_WAIT="0")
        self.assertEqual(rc, 75)
        self.assertEqual(err, "[build-slot] waiting: 1/2 busy — slot1: reserved; slot2: ?\n")
        # Once slot2 frees, the CARGO_SLOTS=2 arrival takes slot2 without waiting for slot1.
        fcntl.flock(slot2, fcntl.LOCK_UN)
        rc, out, _ = self.cargo("build", CARGO_SLOTS="2", CARGO_SLOT_WAIT="0")
        self.assertEqual((rc, out), (0, "args=build held=1 jobs=2\n"))
        with open(os.path.join(self.state, "slot2.lock")) as f:
            self.assertEqual(json.load(f)["cmd"], "cargo build")
        self.assertEqual(os.path.getsize(os.path.join(self.state, "slot1.lock")), 0)

    def test_same_timestamp_breaks_tie_by_pid(self):
        module = self.load()
        os.makedirs(self.waiting, exist_ok=True)
        self.fake_waiter(100, 1000.0, slots=1)
        self.fake_waiter(200, 1000.0, slots=1)
        fd1 = os.open(module.slot_path(1), os.O_RDWR | os.O_CREAT, 0o644)
        self.addCleanup(os.close, fd1)
        self.assertIsNone(module.try_slots([fd1], ["check"], (1000.0, 200)))
        self.assertIsNone(module.try_slots([fd1], ["check"], (1000.0, 150)))
        self.assertEqual(module.try_slots([fd1], ["check"], (1000.0, 100)), (1, fd1))

    def test_waiter_without_slots_field_still_protects_slot1(self):
        self.fake_waiter(999992, time.time() - 10, slots=None)
        rc, _, _ = self.cargo("build", CARGO_SLOTS="1", CARGO_SLOT_WAIT="0")
        self.assertEqual(rc, 75)
        rc, out, _ = self.cargo("build", CARGO_SLOTS="2", CARGO_SLOT_WAIT="0")
        self.assertEqual((rc, out), (0, "args=build held=1 jobs=2\n"))

    def test_fail_fast_when_busy(self):
        self.hold(CARGO_SLOTS="1")
        rc, out, err = self.cargo("build", CARGO_SLOTS="1", CARGO_SLOT_WAIT="0")
        self.assertEqual((rc, out), (75, ""))
        self.assertRegex(err, r"^\[build-slot\] waiting: 1/1 busy — slot1: .*\n$")
        self.assertEqual(os.listdir(self.waiting), [])

    def test_fail_fast_tolerates_a_status_probe(self):
        module = self.load()
        os.makedirs(self.state)
        probe = os.open(module.slot_path(1), os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(probe, fcntl.LOCK_SH)
        # The probe ends while acquire() sleeps before its retry.
        with mock.patch.dict(os.environ, {"CARGO_SLOTS": "1", "CARGO_SLOT_WAIT": "0"}), \
                mock.patch.object(module.time, "sleep", lambda _: os.close(probe)):
            slot_fd = module.acquire(["build"])
        self.addCleanup(os.close, slot_fd)
        self.assertIn("slot1: busy", self.status(CARGO_SLOTS="1"))

    def test_shared_lock_on_slot1_falls_through_to_slot2(self):
        module = self.load()
        os.makedirs(self.waiting, exist_ok=True)
        probe = os.open(module.slot_path(1), os.O_RDWR | os.O_CREAT, 0o644)
        self.addCleanup(os.close, probe)
        fcntl.flock(probe, fcntl.LOCK_SH)
        # A shared lock on slot1 must not stall the queue head when slot2 is free.
        self.fake_waiter(1001, 100.0, slots=2)
        self.fake_waiter(1002, 200.0, slots=2)
        fds = [os.open(module.slot_path(n), os.O_RDWR | os.O_CREAT, 0o644)
               for n in (1, 2)]
        for fd in fds:
            self.addCleanup(os.close, fd)
        got = module.try_slots(fds, ["check"], (100.0, 1001))
        self.assertEqual(got, (2, fds[1]))

    def test_waiter_is_locked_and_written_before_it_is_visible(self):
        module = self.load()
        os.makedirs(self.waiting)
        seen = []

        def rename(src, dst):
            self.assertTrue(os.path.basename(src).startswith("."))
            self.assertTrue(module.locked_by_other(src))
            self.assertTrue(module.locked_by_other(module.QUEUE_LOCK))
            self.assertIn("waiting_since", module.read_json(src))
            self.assertFalse(os.path.exists(dst))
            seen.append(dst)
            raise module.Interrupted(signal.SIGTERM)

        with mock.patch.object(module.os, "rename", rename), \
                self.assertRaises(module.Interrupted):
            module.wait([], ["build"], time.monotonic(), 120)
        self.assertEqual(len(seen), 1)
        self.assertEqual(os.listdir(self.waiting), [])

    def test_heartbeat_does_not_burst_after_clock_jump(self):
        module = self.load()
        os.makedirs(self.waiting)
        ticks = iter([0.0, 500.0, 501.0, 502.0])
        messages = []
        calls = [0]

        def try_on_third(_fds, _args, _my_key=None, **_kwargs):
            calls[0] += 1
            return (1, -1) if calls[0] >= 3 else None

        with mock.patch.object(module.time, "monotonic", lambda: next(ticks)), \
                mock.patch.object(module.time, "sleep", lambda _: None), \
                mock.patch.object(module, "try_slots", try_on_third), \
                mock.patch.object(module, "say", messages.append):
            module.wait([1], ["build"], 0.0, 120.0)
        waiting_msgs = [m for m in messages if m.startswith("[build-slot] waiting")]
        self.assertEqual(len(waiting_msgs), 2)

    def test_invalid_numbers_warn_and_fall_back(self):
        for value in ("0", "-1", "x", "1.5"):
            with self.subTest(value=value):
                rc, out, err = self.cargo(shim=SCRIPT, CARGO_SLOTS=value)
                self.assertEqual((rc, out), (0, "slot1: free\nslot2: free\nwaiting: none\n"))
                self.assertIn("invalid CARGO_SLOTS=%r, using 2" % value, err)
        for value in ("0", "x", "nan", "inf"):
            with self.subTest(value=value):
                rc, _, err = self.cargo("build", CARGO_SLOT_REPORT_EVERY=value)
                self.assertEqual(rc, 0)
                self.assertIn("invalid CARGO_SLOT_REPORT_EVERY=%r, using 120" % value, err)

    # Status

    def test_status_free(self):
        self.assertEqual(self.status(), "slot1: free\nslot2: free\nwaiting: none\n")
        self.assertEqual(self.status(CARGO_SLOTS="1"), "slot1: free\nwaiting: none\n")
        self.assertEqual(self.status(CARGO_SLOTS=""), self.status())

    def test_status_busy_and_waiting_with_labels(self):
        one = self.hold("a", CARGO_SLOT_LABEL="mine", T3_THREAD_TITLE="thread")
        two = self.hold("b", T3_THREAD_TITLE="thread")
        three = self.queue()
        self.assertRegex(self.status(), (
            r"^slot1: busy \d+s  pid {0}  cargo build  \[mine\]\n       cwd {3}\n"
            r"slot2: busy \d+s  pid {1}  cargo build  \[thread\]\n       cwd {3}\n"
            r"waiting: pid {2}  waited \d+s  cargo check\n         cwd {3}\n$"
        ).format(one.pid, two.pid, three.pid, self.home))

    def test_status_locked_slot_without_record_is_not_free(self):
        os.makedirs(self.state)
        with open(os.path.join(self.state, "slot1.lock"), "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.assertEqual(self.status(CARGO_SLOTS="1"), "slot1: busy ?\nwaiting: none\n")

    def test_status_reaps_dead_waiters(self):
        self.hold(CARGO_SLOTS="1")
        waiter = self.queue(CARGO_SLOTS="1")
        unpublished = os.path.join(self.waiting, ".tmp.1.json")
        open(unpublished, "w").close()
        waiter.kill()
        waiter.wait(TIMEOUT)
        self.assertTrue(os.path.exists(self.wait_file(waiter)))
        self.assertIn("waiting: none\n", self.status(CARGO_SLOTS="1"))
        self.assertEqual(os.listdir(self.waiting), [os.path.basename(unpublished)])

    # Signals

    def test_signals_reach_the_build_and_come_back(self):
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(sig=sig):
                p = self.hold()
                p.send_signal(sig)
                _, err = p.communicate(timeout=TIMEOUT)
                self.assertEqual((p.returncode, err), (-sig, ""))
        self.assertIn("slot1: free\n", self.status())

    def test_build_killed_by_sigkill(self):
        with open(self.real, "w") as f:
            f.write("#!/bin/sh\nkill -KILL $$\n")
        self.assertEqual(self.cargo("build"), (-signal.SIGKILL, "", ""))

    def test_signal_while_waiting_removes_the_waiter(self):
        self.hold(CARGO_SLOTS="1")
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(sig=sig):
                p = self.queue(CARGO_SLOTS="1")
                p.send_signal(sig)
                out, err = p.communicate(timeout=TIMEOUT)
                self.assertEqual((p.returncode, out), (-sig, ""))
                self.assertNotIn("Traceback", err)
                self.assertEqual(os.listdir(self.waiting), [])

    def test_ignored_hangup_stays_ignored(self):
        with open(self.real, "w") as f:
            f.write(
                "#!/usr/bin/env python3\n"
                "import os, signal, sys, time\n"
                "signal.signal(signal.SIGHUP, lambda *_: sys.exit(99))\n"
                "gate = os.environ['GATE']\n"
                "open('%s.started.%d' % (gate, os.getppid()), 'w').close()\n"
                "while not os.path.exists(gate):\n"
                "    time.sleep(0.05)\n"
            )
        self.hold("a", CARGO_SLOTS="1")
        p = self.popen("check", ignore=signal.SIGHUP, CARGO_SLOTS="1",
                       GATE=os.path.join(self.home, "b"))
        self.addCleanup(self.release, "b")
        until(lambda: os.path.exists(self.wait_file(p)))
        p.send_signal(signal.SIGHUP)
        self.release("a")
        until(lambda: os.path.exists(os.path.join(self.home, "b.started.%d" % p.pid)))
        p.send_signal(signal.SIGHUP)
        self.release("b")
        p.communicate(timeout=TIMEOUT)
        self.assertEqual(p.returncode, 0)

    # Installation

    def test_refuses_to_exec_itself(self):
        for real in (self.shim, SCRIPT):
            for args in (["build"], ["fmt"]):
                with self.subTest(real=real, args=args):
                    rc, out, err = self.cargo(*args, CARGO_SLOT_REAL=real)
                    self.assertEqual((rc, out), (1, ""))
                    self.assertIn("is this shim, not the real cargo", err)

    def test_missing_real_cargo(self):
        for bad in ("/nonexistent/cargo", self.home):
            with self.subTest(bad=bad):
                rc, _, err = self.cargo("build", CARGO_SLOT_REAL=bad)
                self.assertEqual(rc, 127)
                self.assertIn("real cargo not found at " + bad, err)

    def test_shebang_is_portable(self):
        with open(SCRIPT) as f:
            self.assertEqual(f.readline(), "#!/usr/bin/env python3\n")
        self.assertTrue(os.access(SCRIPT, os.X_OK))

    @unittest.skipUnless(shutil.which("zsh"), "zsh not installed")
    def test_zshenv_snippet_in_a_bare_environment(self):
        with open(os.path.join(self.home, ".zshenv"), "w") as f:
            f.write('path=("$HOME/.cargo/bin" $path)\n'
                    'path=("$HOME/bin" ${path:#$HOME/bin})\n')
        out = subprocess.check_output(
            ["env", "-i", "HOME=" + self.home, shutil.which("zsh"), "-c",
             "which cargo; cargo build"], encoding="utf-8", timeout=TIMEOUT)
        self.assertEqual(out, self.shim + "\nargs=build held=1 jobs=2\n")


if __name__ == "__main__":
    unittest.main()
