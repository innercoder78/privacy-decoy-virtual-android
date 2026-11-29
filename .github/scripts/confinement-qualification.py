"""Kernel qualification on a disposable hosted VM. All worker inputs are synthetic."""
import errno
import os
from pathlib import Path
import runpy
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve()
LIMITS = runpy.run_path(str(HERE.with_name("rust-cross-link.py")))
MIB = 1 << 20
NAMES = LIMITS["SEALED_OUTPUTS"]
NAMESPACES = ("pid", "net", "ipc", "uts")
UIDS = (61001, 61002)
FAULTS = ("setup", "mounted", "inspection", "worker", "interrupt", "timeout")


def require(condition, label):
    if not condition:
        raise ValueError(label)


def run(*argv, **kw):
    return subprocess.run(argv, check=True, stdin=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=95, **kw).stdout


def events(path):
    return {k: int(v) for k, v in (line.split() for line in path.read_text().splitlines())}


def aggregate_memory(group):
    phase = group / "aggregate"
    phase.mkdir()
    (phase / "memory.max").write_text(str(64 * MIB))
    (phase / "memory.swap.max").write_text("0")
    (phase / "memory.oom.group").write_text("1")
    before = events(phase / "memory.events")
    children = []
    try:
        for size in (34, 34):
            child = subprocess.Popen(
                [sys.executable, "-IB", "-c",
                 "import sys,time; a=bytearray(int(sys.argv[1])<<20); print('ready',flush=True); time.sleep(30)", str(size)],
                preexec_fn=lambda: (phase / "cgroup.procs").write_text(str(os.getpid())),
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            children.append(child)
            if len(children) == 1:
                require(child.stdout.readline() == b"ready\n" and child.poll() is None, "first-allocation")
        require(all(c.wait(timeout=15) == -signal.SIGKILL for c in children), "aggregate-kill")
        after = events(phase / "memory.events")
        require(all(after[k] > before[k] for k in ("max", "oom", "oom_kill")), "memory-events")
        require(events(phase / "cgroup.events")["populated"] == 0, "memory-descendants")
    finally:
        (phase / "cgroup.kill").write_text("1")
        for c in children:
            c.wait(timeout=5)
            c.stdout.close()
        phase.rmdir()


def storage(volume):
    import zipfile
    archive = volume / "fixture.zip"
    with zipfile.ZipFile(archive, "x", zipfile.ZIP_DEFLATED) as package:
        package.writestr("entry", bytes(2 * MIB))
    LIMITS["extract"](archive, volume / "fit")
    require((volume / "fit/entry").stat().st_size == 2 * MIB, "extraction-fit")
    # Reserve the directory inode before ENOSPC so the shared extractor reaches
    # its size preflight. Release a small allocation to permit directory creation.
    reserve = volume / "reserve"
    with reserve.open("xb") as f:
        os.posix_fallocate(f.fileno(), 0, 128 * 1024)
    dirs = [volume / name for name in ("first", "second")]
    for directory in dirs:
        directory.mkdir()
    files = [open(directory / "fill", "xb", buffering=0) for directory in dirs]
    allocated = [0, 0]
    block = bytes(MIB)
    try:
        for i in range(256):
            n = i % 2
            try:
                allocated[n] += files[n].write(block)
                os.fsync(files[n].fileno())
            except OSError as exc:
                require(exc.errno == errno.ENOSPC and min(allocated) >= MIB, "aggregate-enospc")
                reserve.unlink()
                LIMITS["require_refusal"](lambda: LIMITS["extract"](archive, volume / "over"), "expansion-budget")
                print("enospc two-directories extraction-fit over-budget", flush=True)
                break
        else:
            raise ValueError("missing-enospc")
    finally:
        for f in files:
            f.close()
        for directory in dirs:
            (directory / "fill").unlink()
            directory.rmdir()


def expect_error(action, allowed, label):
    try:
        action()
    except OSError as exc:
        require(exc.errno in allowed, label)
        return
    raise ValueError(label)


def inspect_seal(build, volume):
    seal = LIMITS["seal_outputs"]
    require(all((build / name).read_bytes() == name.encode() for name in NAMES)
            and (build / "extra").is_file(), "producer-files")
    fixtures = volume / "seal-controls"
    fixtures.mkdir()
    for name in (*NAMES, "extra"):
        (fixtures / name).write_bytes(name.encode())
    victim = fixtures / NAMES[0]
    for fault in ("missing", "empty", "hardlink", "symlink", "oversize", "fifo"):
        victim.unlink()
        if fault == "empty":
            victim.touch()
        elif fault == "hardlink":
            os.link(fixtures / "extra", victim)
        elif fault == "symlink":
            victim.symlink_to(fixtures / NAMES[1])
        elif fault == "oversize":
            with victim.open("xb") as out:
                out.truncate((128 << 20) + 1)
        elif fault == "fifo":
            os.mkfifo(victim)
        dest = volume / "rejected"
        try:
            seal(fixtures, dest)
        except FileNotFoundError:
            require(fault == "missing", "seal-missing")
        except ValueError as exc:
            require(fault != "missing" and exc.args == ("output-type",), "seal-type")
        else:
            raise ValueError("seal-accepted")
        shutil.rmtree(dest)
        victim.unlink(missing_ok=True)
        victim.write_bytes(NAMES[0].encode())
    shutil.rmtree(fixtures)
    sealed = volume / "sealed"
    seal(build, sealed)
    require(set(p.name for p in sealed.iterdir()) == set(NAMES), "sealed-inventory")
    for f in (sealed, *sealed.iterdir()):
        require(f.stat().st_uid == 0 and not f.stat().st_mode & 0o222, "sealed-ownership")
    run("mount", "--bind", sealed, sealed)
    run("mount", "-o", "remount,bind,ro,noexec,nosuid,nodev", sealed)
    return sealed

CAGE_CASES = ("positive", *NAMESPACES, "fd", "writable-input", "exec", "filter", "syscall", "identity", "privilege")
REFUSALS = (*NAMESPACES, "fd", "writable-input", "exec", "filter", "syscall", "identity", "privilege", "sealed-write", "sealed-mount")
OBS = ("missing-memory incorrect-swap over-limit-storage", "aggregate workers=2 memory-max=67108864 swap-max=0 max-increased oom-increased oom-kill-increased populated=0", "storage", *("cage-" + c for c in (*CAGE_CASES,"produce")),
       "producer", "seal five-files missing empty hardlink symlink oversized fifo ownership",
       "inspector readonly noexec write-denied inventory controls", "cleanup")


def cage_worker(case, uid, parent):
    import ctypes
    import socket
    if case not in ("filter", "syscall"):
        LIMITS["seccomp"]()
    require(os.getresuid() == (uid,) * 3 and os.getresgid() == (uid,) * 3 and not os.getgroups(), "identity")
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    require(all(int(status[k], 16) == 0 for k in ("CapEff", "CapPrm", "CapBnd", "CapAmb"))
            and int(status["NoNewPrivs"]) == 1, "privilege")
    for ns, original in zip(NAMESPACES, parent, strict=True):
        require(os.readlink("/proc/self/ns/" + ns) != original, ns)
    require(len(Path("/proc/net/route").read_text().splitlines()) == 1, "net")
    for fd in Path("/proc/self/fd").iterdir():
        try:
            target = os.readlink(fd)
        except FileNotFoundError:
            continue
        require(int(fd.name) < 3 and target == "/dev/null", "fd")
    def socketpair():
        first, second = socket.socketpair()
        first.close()
        second.close()
    if case == "syscall":
        expect_error(socketpair, {errno.EPERM}, "syscall")
    for family in (socket.AF_UNIX, socket.AF_INET, socket.AF_INET6):
        def create():
            with socket.socket(family):
                pass
        expect_error(create, {errno.EPERM}, "filter")
    expect_error(socketpair, {errno.EPERM}, "syscall")
    libc = ctypes.CDLL(None, use_errno=True)
    require(libc.unshare(0) == -1 and ctypes.get_errno() == errno.EPERM, "filter")
    require(int(status["Seccomp"]) == 2, "filter")
    expect_error(lambda: Path("/inputs/test").touch(), {errno.EROFS}, "writable-input")
    out = Path("/out")
    exe = out / "probe"
    exe.write_bytes(b"#!/bin/bash\nexit 0\n")
    exe.chmod(0o755)
    expect_error(lambda: run(exe), {errno.EACCES}, "exec")
    if uid == UIDS[1]:
        sealed = Path("/sealed")
        require(set(p.name for p in sealed.iterdir()) == set(NAMES), "sealed-inventory")
        flags = os.statvfs(sealed).f_flag
        if case != "sealed-write":
            require(flags & os.ST_RDONLY and flags & os.ST_NOEXEC, "sealed-mount")
        expect_error(lambda: (sealed / NAMES[0]).open("ab"), {errno.EROFS, errno.EACCES}, "sealed-write")
        require(all((sealed / n).read_bytes() == n.encode() for n in NAMES), "sealed-data")
    LIMITS["audit_build"](uid, parent[1])
    if case == "inspection-failure":
        raise SystemExit(74)
    if case == "produce":
        for name in NAMES:
            (out / name).write_bytes(name.encode())
        (out / "extra").touch()


def cage(volume, group, uid, case="positive"):
    phase = group / "cage"
    phase.mkdir()
    (phase / "memory.max").write_text(str(8 << 30))
    (phase / "memory.swap.max").write_text("0")
    LIMITS["memory_bounds"](phase)
    output = volume / ("build" if uid == UIDS[0] else "inspect")
    output.mkdir(exist_ok=True)
    os.chown(output, uid, uid)
    run("mount", "--bind", output, output)
    run("mount", "-o", "remount,bind,nosuid,nodev," + ("exec" if case == "exec" else "noexec"), output)
    ids = [os.readlink("/proc/self/ns/" + ns) for ns in NAMESPACES]
    args = ["bwrap", "--die-with-parent", "--new-session"]
    for ns in NAMESPACES:
        if case != ns:
            args += ["--unshare-" + ns]
    args += ["--ro-bind", str(volume / "host-usr"), "/usr", "--symlink", "usr/bin", "/bin",
             "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64", "--proc", "/proc",
             "--remount-ro", "/proc", "--dir", "/dev", "--ro-bind", "/dev/null", "/dev/null",
             "--bind" if case == "writable-input" else "--ro-bind", str(volume / "inputs"), "/inputs",
             "--ro-bind", str(HERE), "/confinement-qualification.py", "--ro-bind",
             str(HERE.with_name("rust-cross-link.py")), "/rust-cross-link.py",
             "--ro-bind", str(phase), "/limits", "--bind", str(output), "/out"]
    if uid == UIDS[1]:
        args += ["--bind" if case in ("sealed-mount","sealed-write") else "--ro-bind",
                 str(volume / "sealed"), "/sealed"]
    actual = UIDS[1] if case == "identity" else uid
    args += ["--remount-ro", "/", "--clearenv", "--setenv", "PATH", "/usr/bin:/bin",
             "--setenv", "LANG", "C", "--", "/usr/bin/setpriv", "--reuid", str(actual),
             "--regid", str(actual), "--clear-groups", "--no-new-privs", "--bounding-set=-all",
             "--inh-caps=-all", "--ambient-caps=-all", "/usr/bin/python3", "-IB",
             "/confinement-qualification.py", "worker", case, str(uid), *ids]
    # bwrap closes extra descriptors itself. For the negative control create an
    # inherited harmless FD across an exec inside the already isolated cage.
    if case == "privilege":
        args[args.index("--bounding-set=-all")] = "--bounding-set=-all,+net_bind_service"
    try:
        with open("/dev/null", "r+b") as null, tempfile.TemporaryFile(dir=volume) as sentinel:
            os.set_inheritable(sentinel.fileno(), True)
            result = subprocess.run(args, stdin=null, stdout=null, stderr=null, close_fds=True, timeout=20,
                                    preexec_fn=lambda: (phase / "cgroup.procs").write_text(str(os.getpid())))
        expected = 74 if case == "inspection-failure" else (0 if case in ("positive","produce") else 40 + REFUSALS.index(case))
        require(result.returncode == expected, "cage-" + case)
    finally:
        (phase / "cgroup.kill").write_text("1")
        require(events(phase / "cgroup.events")["populated"] == 0, "producer-alive")
        phase.rmdir()
        run("umount", output)


def stage_fixture_image(backing, volume, size):
    with backing.open("xb") as f:
        os.posix_fallocate(f.fileno(), 0, size)
        require(os.fstat(f.fileno()).st_blocks * 512 >= size, "preallocation")
    require(shutil.disk_usage(backing.parent).free >= 1 << 30, "reserve")
    run("mkfs.ext4", "-q", "-F", "-m", "0", backing)
    run("mount", "-o", "loop,nosuid,nodev", backing, volume)
    LIMITS["filesystem_limit"](volume)
    fs = os.statvfs(volume)
    require(size // 2 < fs.f_blocks * fs.f_frsize <= size, "filesystem-capacity")


def unit(root, fault):
    group = LIMITS["memory_group"]()
    leaf = group / "supervisor"
    leaf.mkdir()
    (leaf / "cgroup.procs").write_text(str(os.getpid()))
    (group / "cgroup.subtree_control").write_text("+memory")
    (root / "started").touch()
    for _ in range(100):
        if (root / "admitted").exists():
            break
        time.sleep(0.1)
    else:
        raise ValueError("unobserved-unit")
    run("mount", "--make-rprivate", "/")
    volume = root / "volume"
    volume.mkdir()
    if fault == "setup":
        raise SystemExit(71)
    size = 10 << 30 if fault in ("positive","inspection") else 64 * MIB
    backing = root / "image"
    require(shutil.disk_usage(root).free >= size + (1 << 30), "reserve")
    stage_fixture_image(backing, volume, size)
    # The observer retains the backing name until it verifies loop detachment.
    if fault == "mounted":
        raise SystemExit(72)
    if fault in ("interrupt", "timeout", "worker"):
        child = subprocess.Popen([sys.executable, "-IB", "-c",
            "import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); print('ready',flush=True); time.sleep(120)"],
            stdout=subprocess.PIPE)
        require(child.stdout.readline() == b"ready\n", "descendant-ready")
        child.stdout.close()
        (root / "pending").write_text(str(child.pid))
        (root / "pending").rename(root / "ready")
        for _ in range(200):
            if (root / "observed").exists():
                break
            time.sleep(0.05)
        else:
            raise ValueError("missing-external-observation")
        if fault == "worker":
            failed = subprocess.run([sys.executable, "-IB", "-c", "raise SystemExit(73)"])
            require(failed.returncode == 73, "worker-injection")
            raise SystemExit(failed.returncode)
        time.sleep(120)
        raise ValueError("deadline")
    if fault == "storage":
        storage(volume)
        return
    LIMITS["limit_controls"](group, root)
    print("missing-memory incorrect-swap over-limit-storage", flush=True)
    aggregate_memory(group)
    print("aggregate workers=2 memory-max=67108864 swap-max=0 max-increased oom-increased oom-kill-increased populated=0", flush=True)
    require(os.statvfs(volume).f_blocks * os.statvfs(volume).f_frsize > 9 << 30, "fixed-volume")
    print("storage", flush=True)
    LIMITS["host_runtime"](volume)
    inputs = volume / "inputs"
    inputs.mkdir(mode=0o777)
    inputs.chmod(0o777)
    for case in (*CAGE_CASES,"produce"):
        cage(volume, group, UIDS[0], case)
        print("cage-" + case, flush=True)
    print("producer", flush=True)
    inspect_seal(volume / "build", volume)
    print("seal five-files missing empty hardlink symlink oversized fifo ownership", flush=True)
    cage(volume, group, UIDS[1])
    if fault == "inspection":
        cage(volume, group, UIDS[1], "inspection-failure")
        raise SystemExit(74)
    run("mount","-o","remount,bind,rw,noexec,nosuid,nodev",volume / "sealed")
    cage(volume, group, UIDS[1], "sealed-mount")
    (volume / "sealed" / NAMES[0]).chmod(0o666)
    cage(volume, group, UIDS[1], "sealed-write")
    print("inspector readonly noexec write-denied inventory controls", flush=True)
    run("umount", volume / "sealed")
    run("umount", volume)
    print("cleanup", flush=True)

def evidence(data, code):
    require(code == 0 and data == b"".join((v + "\n").encode() for v in OBS), "unit-evidence")


def properties(name):
    fields = ("Result", "ExecMainStatus", "ControlGroup", "ActiveState")
    raw = run("systemctl", "show", name, *(p for k in fields for p in ("-p", k)))
    return dict(row.split("=", 1) for row in raw.decode("ascii").splitlines())


def verify_disposal(group, root):
    image = root / "image"
    for _ in range(50):
        active = bool(image.exists() and run("losetup", "-j", image).strip())
        if not group.exists() and not active and not os.path.ismount(root / "volume"):
            return
        time.sleep(0.1)
    raise ValueError("external-disposal")


def observe_case(fault):
    import uuid
    name = "pdva-qualification-" + uuid.uuid4().hex + ".service"
    with tempfile.TemporaryDirectory(dir="/var/tmp") as temp:
        root = Path(temp)
        # All data passed to the journal is suppressed. The service's root-only
        # protocol file is read once with a fixed bound by this external process.
        args = ["systemd-run", "--quiet", "--unit", name, "--slice=system.slice", "--service-type=exec"]
        for item in ("RuntimeMaxSec=" + ("20" if fault == "timeout" else "300"),
                     "TimeoutStopSec=2", "KillMode=control-group", "MemoryMax=8589934592",
                     "MemorySwapMax=0", "OOMPolicy=continue", "PrivateMounts=yes", "Delegate=memory",
                     "RemainAfterExit=yes", "StandardError=null", "StandardOutput=file:" + str(root/"report")):
            args += ["-p", item]
        group = Path("/sys/fs/cgroup/system.slice") / name
        try:
            run(*args, "--", "/usr/bin/python3", "-IB", HERE, "unit", root, fault)
            deadline = time.monotonic() + 310
            while time.monotonic() < deadline:
                state = properties(name)
                if (root / "started").exists() and not (root / "admitted").exists():
                    require(state["ControlGroup"] == "/system.slice/" + name and
                            events(group / "cgroup.events")["populated"] == 1, "unit-cgroup")
                    LIMITS["memory_bounds"](group)
                    (root / "admitted").touch()
                if (root / "ready").exists() and not (root / "observed").exists():
                    child = Path("/proc") / str(int((root / "ready").read_text()))
                    require(child.is_dir() and state["ControlGroup"] + "/supervisor" in (child/"cgroup").read_text(),
                            "external-live-group")
                    require(os.readlink(child/"ns/mnt") != os.readlink("/proc/self/ns/mnt")
                            and any(row.split()[4] == str(root/"volume") for row in
                                    (child/"mountinfo").read_text().splitlines()), "external-live-mount")
                    require(bool(run("losetup","-j",root/"image").strip()), "external-live-loop")
                    (root / "observed").touch()
                    if fault == "interrupt":
                        run("systemctl", "kill", "--kill-whom=main", "--signal=SIGKILL", name)
                        break
                if state["ActiveState"] == "failed" or (root / "done").exists():
                    break
                time.sleep(0.1)
            else:
                raise ValueError("unit-deadline")
            for _ in range(100):
                state = properties(name)
                if state["ActiveState"] == "failed" or state["ActiveState"] == "active" and (
                        root / "done").exists() and run("systemctl","show",name,"-p","SubState","--value").strip() == b"exited":
                    break
                time.sleep(0.1)
            else:
                raise ValueError("ambiguous-unit-state")
            expected = {"setup": ("exit-code", 71), "mounted": ("exit-code", 72),
                        "worker": ("exit-code", 73), "inspection": ("exit-code", 74),
                        "interrupt": ("signal", 9), "timeout": ("timeout", 15)}
            require((root / "admitted").exists(), "missing-unit-observation")
            result, code = expected.get(fault, ("success", 0))
            require(state["Result"] == result and int(state["ExecMainStatus"]) == code, "unit-result-" + fault)
            if fault in ("worker","timeout","interrupt"):
                require((root / "observed").is_file(), "missing-external-observation")
                pid = int((root / "ready").read_text())
                require(not Path("/proc", str(pid)).exists(), "surviving-descendant")
            with (root/"report").open("rb") as stream:
                report = stream.read(1025)
            if fault == "positive":
                evidence(report, int(state["ExecMainStatus"]))
            elif fault == "storage":
                require(report == b"enospc two-directories extraction-fit over-budget\n", "storage-evidence")
            elif fault == "inspection":
                require(report == b"".join((v + "\n").encode() for v in OBS[:-2]), "injected-inspection")
            else:
                require(report == b"", "unexpected-report")
        finally:
            subprocess.run(["systemctl","stop",name],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=12)
            verify_disposal(group, root)
            subprocess.run(["systemctl","reset-failed",name],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=5)
    require(not root.exists(), "backing-disposal")
    if fault == "storage":
        print("PASS aggregate ENOSPC in two directories and both extraction budgets")
    if fault == "positive":
        for row in OBS:
            print("PASS", row)
    print("PASS", fault, "systemd=" + result, "main-status=" + str(code),
          "cgroup=absent loop=absent backing=removed", flush=True)


def main():
    mode, *args = sys.argv[1:]
    if mode == "worker":
        case, user, *parents = args
        if case == "fd" and not os.environ.get("FIXTURE_INHERITED"):
            fd = os.open("/dev/null", os.O_RDONLY)
            os.set_inheritable(fd, True)
            os.execve(sys.executable, [sys.executable, "-IB", __file__, *sys.argv[1:]],
                      {**os.environ, "FIXTURE_INHERITED":"1"})
        try:
            cage_worker(case, int(user), parents)
        except ValueError as exc:
            if exc.args and exc.args[0] in REFUSALS:
                return 40 + REFUSALS.index(exc.args[0])
            raise
    elif mode == "unit":
        root, fault = args
        require(fault in (*FAULTS, "positive", "storage"), "unknown-unit")
        unit(Path(root), fault)
        (Path(root)/"done").touch()
    elif mode == "observe" and not args:
        memory = next(row for row in Path("/proc/meminfo").read_text().splitlines() if row.startswith("MemAvailable:"))
        require(int(memory.split()[1]) * 1024 >= 8 << 30, "runner-capacity")
        for case in ("storage", *FAULTS, "positive"):
            observe_case(case)
    else:
        raise ValueError("unknown-mode")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        # Never forward a fixture path, child output or a raw exception.
        label = str(error) if type(error) is ValueError else ""
        print("FAIL", label if label.isascii() and label.replace("-","").isalnum() and len(label) < 64 else "qualification")
        raise SystemExit(1)
