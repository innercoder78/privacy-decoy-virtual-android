"""Unprivileged controls. No call in this test starts a qualification unit."""
import ast
import os
import shutil
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
from unittest.mock import patch

D = Path(__file__).resolve().parent
S = D / "rust-cross-link.py"
I = D / "inspect-rust-cross-link.py"
Q = D / "confinement-qualification.py"
W = D.parent / "workflows" / "confinement-qualification.yml"


def check(ok, reason):
    if not ok:
        raise AssertionError(reason)


def refusal(fn, reason):
    try:
        fn()
    except (ValueError, AssertionError) as error:
        check(error.args == (reason,), "unexpected refusal")
    else:
        raise AssertionError("missing refusal " + reason)


def lock_controls():
    s = runpy.run_path(str(S))
    names = {"command": ("refused",), "supervise": (), "supervised_experiment": (), "fetch": (None, None, None),
             "acquire": (None,), "release_sources": (None,None),
             "verify_sources": (None,), "authenticated": (None,None,None),
             "verify_distribution": (None,None), "prefix_install": (None,None,None),
             "worker": ("build",61001,""), "run_cage": (None,None,"build",61001,None,None)}
    # Validate the first executable statement and prove a removed guard is detected,
    # without executing any branch of a mutated legacy implementation.
    def guards(tree):
        for name in names:
            node = next(v for v in tree.body if isinstance(v,ast.FunctionDef) and v.name == name)
            check(node.body and ast.unparse(node.body[0]) == "raise ValueError('confinement-unverified')", "lock-" + name)
    guards(ast.parse(S.read_bytes()))
    for name, args in names.items():
        tree = ast.parse(S.read_bytes())
        next(v for v in tree.body if getattr(v,"name","") == name).body.pop(0)
        refusal(lambda: guards(tree), "lock-" + name)
        refusal(lambda: s[name](*args), "confinement-unverified")
    i = runpy.run_path(str(I))
    try:
        i["native_artifact"](None,None,None)
    except i["Reject"] as error:
        check(str(error) == "confinement-unverified","inspector reason")
    else:
        raise AssertionError("callable inspector active")
    refusal(lambda: i["layout"](None), "confinement-unverified")
    check("account_map" not in i and "witness" not in i, "external inspection callbacks")
    for mode in ("build","inspect","preflight","control-filter","control-net","unrecognized"):
        out = subprocess.run([sys.executable,"-IB",S,"worker",mode,"61001","synthetic"],capture_output=True)
        check(out.returncode == 32 + s["WORKER_REASONS"].index("confinement-unverified"),"worker CLI")
    out = subprocess.run([sys.executable,"-IB",S,"supervise","a"*40,"20261127.1.0"],capture_output=True)
    check(out.returncode != 0 and b"confinement-unverified" in out.stdout, "supervisor CLI")
    out = subprocess.run([sys.executable,"-IB",S,"--verify-source-trees","absent"],capture_output=True)
    check(out.returncode != 0 and b"confinement-unverified" in out.stderr, "source CLI")
    for args in (("--layout","absent"),("--artifact","absent","absent","absent")):
        out = subprocess.run([sys.executable,"-IB",I,*args],capture_output=True)
        check(out.returncode != 0 and b"confinement-unverified" in out.stderr,"inspector CLI")
    workflow = (W.parent/"rust-cross-link.yml").read_text()
    check(workflow.index("run: exit 1") < workflow.index("uses: actions/checkout"),"workflow stop")


def report_controls():
    q = runpy.run_path(str(Q))
    data = b"".join((r + "\n").encode() for r in q["OBS"])
    q["evidence"](data,0)
    for damaged, status in ((data[:-1],0),(data+b"extra\n",0),(data[4:],0),(data,1)):
        refusal(lambda: q["evidence"](damaged,status), "unit-evidence")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root/"memory.events").write_text("max 1\noom 1\noom_kill 1\n")
        check(q["events"](root/"memory.events")["oom_kill"] == 1,"events")
        group = root / "group"
        q["verify_disposal"](group,root)
        group.mkdir()
        with patch("time.sleep"):
            refusal(lambda: q["verify_disposal"](group,root), "external-disposal")
            group.rmdir()
            with patch("os.path.ismount",return_value=True):
                refusal(lambda: q["verify_disposal"](group,root), "external-disposal")
            (root/"image").touch()
            with patch.dict(q["verify_disposal"].__globals__, run=lambda *args: b"loop"):
                refusal(lambda: q["verify_disposal"](group,root), "external-disposal")
    print("PASS portable evidence truncation, nonzero exit and fixed-order controls")


def authorization_controls():
    # Run the workflow's comparison lines verbatim, before the host OS checks.
    text = W.read_text()
    check(text.splitlines()[1] == "on: workflow_dispatch" and text.count("sudo -n") == 1
          and text.index("ImageVersion:?}") < text.index("uses: actions/checkout") < text.index("sudo -n"),
          "manual-only authorization ordering")
    shared = {node.slice.value for node in ast.walk(ast.parse(Q.read_bytes()))
              if isinstance(node,ast.Subscript) and getattr(node.value,"id","") == "LIMITS"}
    check(shared == {"SEALED_OUTPUTS","audit_build","extract","filesystem_limit","host_runtime",
                     "limit_controls","memory_bounds","memory_group","require_refusal","seal_outputs","seccomp"},
          "qualification operation inventory")
    shell = text.split("        run: |\n", 1)[1].split('          [[ "$(uname', 1)[0]
    bash = str(Path(os.environ.get("ProgramFiles", ""), "Git/bin/bash.exe")) if os.name == "nt" else shutil.which("bash")
    values = dict(GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REPOSITORY="innercoder78/privacy-decoy-virtual-android",
                  GITHUB_REF="refs/heads/main", GITHUB_REF_PROTECTED="true", ALLOWED_RUN="123", GITHUB_RUN_ID="123", ALLOWED_SHA="a"*40, GITHUB_SHA="a"*40,
                  ALLOWED_ACTOR="432", GITHUB_ACTOR_ID="432", GITHUB_TRIGGERING_ACTOR="fixture",
                  GITHUB_ACTOR="fixture", GITHUB_RUN_ATTEMPT="1", HOSTED="github-hosted", RUNNER_OS="Linux",
                  RUNNER_ARCH="X64", ImageOS="ubuntu24", ImageVersion="fixture", ALLOWED_IMAGE="fixture")
    for key in (None,*values):
        env = {**os.environ, **values}
        if key:
            env[key] = "incorrect"
        result = subprocess.run([bash,"--noprofile","--norc","-c",shell],env=env,capture_output=True)
        check((result.returncode == 0) == (key is None), "authorization-" + str(key))
    for key in ("ALLOWED_SHA","ALLOWED_RUN","ALLOWED_ACTOR","ALLOWED_IMAGE"):
        env = {**os.environ, **values, key: ""}
        result = subprocess.run([bash,"--noprofile","--norc","-c",shell],env=env,capture_output=True)
        check(result.returncode != 0, "missing-" + key)
    print("PASS exact workflow authorization comparisons and individual mismatches")


if __name__ == "__main__":
    lock_controls()
    report_controls()
    authorization_controls()
    print("PASS operation refusals, direct dispatch and guard removal")
