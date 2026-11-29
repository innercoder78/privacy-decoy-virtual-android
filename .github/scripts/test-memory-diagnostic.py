#!/usr/bin/env python3
"""Source, desktop JVM and unsigned-package checks; never installs or runs Android."""
import argparse
import ast
import hashlib
import inspect
import io
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
import stat
import time
import zlib

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / 'android/memory-diagnostic'
JAVA = MODULE / 'src/main/java/org/pdva/memorydiagnostic'
NS = '{http://schemas.android.com/apk/res/android}'

# Public source evidence, derived from canonical Git blobs at this exact base.
# This is a review boundary, not authentication of the machine or this verifier.
SOURCE_BASE = '69a7165043e1e7fc565a9ff10f044adc4874c595'
BUILD_PATH = 'android/memory-diagnostic/build.gradle'
REVIEWED_FILES = frozenset({
    '.github/scripts/test-memory-diagnostic.py',
    'docs/evidence/gate-0-companion-source-controls.md',
    'docs/evidence/README.md',
})
PROTECTED = {
    'build': (9, '9d2f3c65e56afe1ddbb172e8315f63071b6a0bda8c69a75e6a71072c79ac0816'),
    'checks': (30, 'bc602236d6d38c868b7257b5cf5efdf6962b08502db68466dd535159abb2c3d4'),
    'cleanup': (1, '2d2854e1726811fc5703c325f71ba3ab541ae28e41853b06a870d1ad615deeba'),
    'diagnostic': (7, '4256dfa721e55f8217d4253546fcdaa8dbeced4353f94981ee79847e6bf4aa7e'),
    'governance': (109, '384c3a4289c41a25e00a5a90f5eaee5f5a8b7208438fe8de099ad359cb57c45c'),
    'host': (22, 'dd352694ada63116991b5e8743f36b23e170b435c49d1614e1beb7ba77e703da'),
    'lock': (1, '9fee0fc620a37c57b9fa5be64d24ecdda0335d024486697fa54e4aaa3404b751'),
}
# One reviewed documentation-only transition, not a new historical baseline.
# Derived from SOURCE_BASE with ONLY this commit's README.md blob substituted.
# --verify-readme-update recomputes the transition from immutable Git objects.
README_UPDATE_COMMIT = '7bbdec67825d4c88d8789d3db643f3bc97ee777f'
README_UPDATE_PARENT = 'f272de8207586ee2ec84412f6057ea580f0d0611'
README_UPDATE_SHA256 = 'dd73f7da0c2f9cbb3a647c4e8452a79d7fdfb7e4d6f2865ba2392d0f8705bfe4'
README_UPDATE_GOVERNANCE = (109, '27162b9af9a45f36a674d76895817ea37285f6ef38487332325f0127f11400ab')
# Separate current-state addition; never replace historical receipts above.
ADR_PRIOR_COMMIT = 'e8923e315b603227db4b42c9036c184aed28b6fa'
ADR_PRIOR_CHECKER_SHA256 = 'f31fc60389e9096db8a330d96a5018646874857342ab1423bfeaad45791b7412'
ADR_PATH = 'docs/decisions/ADR-0005-interim-main-branch-protection.md'
ADR_SHA256 = '78e108ca2b5b4ca2660f5b7d101622fd890d1e5cefcf4576beff1bc225a0de87'
MERGE_POLICY_PRIOR = '2e820f5d0ee8319eb428b6e25081479a0fb5c064'
MERGE_POLICY_PRIOR_CHECKER = 'a15344a665099584a029746cb366717784ab5f292659daf5ebd590043279754e'
MERGE_POLICY_SHA256 = 'eb2e6ab7bad2ae4ebf3065251d9d96e5f515f6bccba0183b982acecb389831ca'
DIAGNOSTIC_ADR = 'docs/decisions/ADR-0006-one-attempt-java-memory-diagnostic.md'
DIAGNOSTIC_ADR_SHA256 = '2f74db4471c13deaf060f74701602ef5aa302ee6a8c52b0311d88c09a0a1a485'
BINDING_ADR = 'docs/decisions/ADR-0007-diagnostic-source-binding.md'
BINDING_ADR_SHA256 = '7c3c8d1794a225462ffcb526005d5ec8e4e5bcca085b30d48c41f54b27fbbc24'
BUILD_CHECKOUT = '381ab85afacde557346a80b887841e7f49eef05c'
BUILD_TREE = '192748380b2c14ec2f24bb42d1e40410a03bc2db'
ANDROID_TREE = 'a844105b1373ef121401718e1c5d08cf1d6ca3ce'
BASE_BUILD = b"""plugins { id 'com.android.application' }
android {
    namespace 'org.pdva.memorydiagnostic'
    compileSdk 37
    buildToolsVersion '36.0.0'
    defaultConfig {
        applicationId 'org.pdva.memorydiagnostic'
        minSdk 37
        targetSdk 37
        versionCode 1
        versionName '0.1-diagnostic'
    }
    // Development compilation/packaging only. No installable signed output.
    buildTypes {
        debug { signingConfig null }
        release { signingConfig null; debuggable false; minifyEnabled false }
    }
    compileOptions {
        sourceCompatibility JavaVersion.VERSION_17
        targetCompatibility JavaVersion.VERSION_17
    }
}
// The physical candidate is release-equivalent only. Debug compatibility DEX
// adds an unnecessary surface; no debug APK is an intended diagnostic artifact.
androidComponents.beforeVariants(androidComponents.selector().withBuildType('debug')) { variant ->
    variant.enable = false
}
tasks.register('compileDiagnosticTests', JavaCompile) {
    source = files('src/main/java/org/pdva/memorydiagnostic/Experiment.java',
                   'src/main/java/org/pdva/memorydiagnostic/Attempt.java',
                   'src/test/java/org/pdva/memorydiagnostic/ExperimentTest.java')
    classpath = files()
    destinationDirectory = layout.buildDirectory.dir('diagnostic-tests')
    sourceCompatibility = '17'
    targetCompatibility = '17'
}
tasks.register('diagnosticTest', JavaExec) {
    dependsOn 'compileDiagnosticTests'
    classpath = files(layout.buildDirectory.dir('diagnostic-tests'))
    mainClass = 'org.pdva.memorydiagnostic.ExperimentTest'
}
"""
METADATA_LINES = b'    dependenciesInfo {\n        includeInApk = false\n    }\n'
PROPOSED_BUILD = BASE_BUILD.replace(b'    compileSdk 37\n', b'    compileSdk 37\n' + METADATA_LINES)


class SourceRejection(AssertionError):
    """An identified source assertion, distinct from infrastructure failures."""


def source_require(condition, code):
    if not condition:
        raise SourceRejection(code)


def protected_group(path):
    if path == 'android/gate0-harness/src/main/java/org/pdva/gate0/Session.java':
        return 'lock'
    if path == 'android/memory-diagnostic/src/main/java/org/pdva/memorydiagnostic/Experiment.java':
        return 'cleanup'
    for prefix, group in (('android/gate0-harness/', 'host'),
                          ('android/memory-diagnostic/', 'diagnostic'),
                          ('android/', 'build'), ('.github/', 'checks')):
        if path.startswith(prefix):
            return group
    return 'governance'


def protected_evidence(snapshot):
    """Length-delimited exact path/blob bytes; modes are checked independently."""
    groups = {group: [] for group in PROTECTED}
    for path, (_, data) in snapshot.items():
        if path not in REVIEWED_FILES and path != BUILD_PATH:
            groups[protected_group(path)].append((path, data))
    result = {}
    for group, rows in groups.items():
        digest = hashlib.sha256()
        for path, data in sorted(rows):
            for value in (path.encode('utf-8'), data):
                digest.update(len(value).to_bytes(8, 'big'))
                digest.update(value)
        result[group] = (len(rows), digest.hexdigest())
    return result


def check_baseline(evidence):
    source_require(evidence == (SOURCE_BASE, PROTECTED), 'baseline-evidence')


def check_source_modes(snapshot):
    source_require(isinstance(snapshot, dict) and all(
        isinstance(path, str) and isinstance(entry, tuple) and len(entry) == 2
        and entry[0] == '100644' and isinstance(entry[1], bytes)
        for path, entry in snapshot.items()), 'regular-source-modes')


def check_review_scope(snapshot):
    # These three files need independent full-diff review. Their contents cannot
    # self-certify that review; no wildcard exemption or caller allowlist exists.
    source_require(REVIEWED_FILES <= snapshot.keys(), 'reviewed-file-inventory')


def check_metadata_delta(snapshot):
    source_require(snapshot.get(BUILD_PATH, (None, None))[1] == PROPOSED_BUILD,
                   'exact-companion-delta')


def check_protected_source(snapshot):
    actual = protected_evidence(snapshot)
    for group, expected in PROTECTED.items():
        # Still hash every protected path and byte. Neither the README nor any
        # other governance file is omitted, normalized or generally exempted.
        # check_source_modes independently enforces the unchanged 100644 rule.
        if (group == 'governance' and 'README.md' in snapshot
                and hashlib.sha256(snapshot['README.md'][1]).hexdigest() == README_UPDATE_SHA256):
            expected = README_UPDATE_GOVERNANCE
        source_require(actual[group] == expected, 'protected-' + group)


def verify_companion_delta(snapshot, evidence):
    """Only a source-delta result; never build, signing or operation admission.

    Evidence must be the reviewed public baseline receipt. Unknown/missing
    evidence fails; never derive a replacement baseline from candidate inputs.
    All content outside the exact proposal and enumerated review files is pinned,
    including documentation, file additions/deletions and the failure ledger.
    """
    check_baseline(evidence)
    check_source_modes(snapshot)
    check_review_scope(snapshot)
    check_metadata_delta(snapshot)
    check_protected_source(snapshot)


def git_source(*arguments):
    return subprocess.check_output(['git', '--no-optional-locks', *arguments], cwd=ROOT, timeout=60)


def check_adr_addition(snapshot):
    entry = snapshot.get(ADR_PATH)
    source_require(entry is not None and entry[0] == '100644'
                   and hashlib.sha256(entry[1]).hexdigest() == ADR_SHA256,
                   'exact-adr-addition')


def check_current_readme(snapshot):
    source_require('README.md' in snapshot and hashlib.sha256(snapshot['README.md'][1]).hexdigest()
                   == README_UPDATE_SHA256, 'current-readme')


def verify_original_adr_source(snapshot, evidence):
    """Historical ADR contract requires the exact addition; no historical fallback.

    Pins come from reviewed code, never the candidate snapshot or receipt.
    Historical verify_companion_delta remains a separate audit-only contract.
    """
    check_baseline(evidence)
    check_source_modes(snapshot)
    check_review_scope(snapshot)
    check_metadata_delta(snapshot)
    check_adr_addition(snapshot)
    check_current_readme(snapshot)
    check_protected_source({p: row for p, row in snapshot.items() if p != ADR_PATH})


def check_merge_policy(snapshot):
    entry = snapshot.get(ADR_PATH)
    source_require(entry is not None and entry[0] == '100644'
                   and hashlib.sha256(entry[1]).hexdigest() == MERGE_POLICY_SHA256,
                   'exact-merge-policy')


def check_diagnostic_adr(snapshot):
    entry = snapshot.get(DIAGNOSTIC_ADR)
    source_require(entry is not None and entry[0] == '100644'
                   and hashlib.sha256(entry[1]).hexdigest() == DIAGNOSTIC_ADR_SHA256,
                   'exact-diagnostic-adr')


def check_binding_adr(snapshot):
    entry = snapshot.get(BINDING_ADR)
    source_require(entry is not None and entry[0] == '100644'
                   and hashlib.sha256(entry[1]).hexdigest() == BINDING_ADR_SHA256,
                   'exact-source-binding-adr')


def check_build_identity(commit, tree, android):
    source_require((commit, tree, android) == (BUILD_CHECKOUT, BUILD_TREE, ANDROID_TREE),
                   'exact-prospective-checkout')


def check_build_checkout(commit):
    tree, android = git_source('rev-parse', commit + '^{tree}', commit + ':android').decode().split()
    check_build_identity(commit, tree, android)


def verify_current_source(snapshot, evidence):
    check_baseline(evidence)
    check_source_modes(snapshot)
    check_review_scope(snapshot)
    check_metadata_delta(snapshot)
    check_merge_policy(snapshot)
    check_diagnostic_adr(snapshot)
    check_binding_adr(snapshot)
    check_current_readme(snapshot)
    check_protected_source({p: row for p, row in snapshot.items() if p not in (ADR_PATH, DIAGNOSTIC_ADR, BINDING_ADR)})


RUST_PREPARATION = {
    '.github/scripts/inspect-rust-cross-link.py': '0c0f09c0bb7cacaca448e9c136421df5a58c5b94068ac663c1c5162c5b321d1c',
    '.github/scripts/rust-cross-link.py': 'e893fd14c185a1b8d2a4a671b1d8f5c3211ef451c79875a2eab3453b4a422188',
    '.github/workflows/rust-cross-link.yml': '1d719e75e7d57a9da09cacd4647524f269f06307859818d8135a39ef0f6dd370',
    '.github/scripts/validate-foundation.py': '1e2af51dacc07328e9901fb27c58258f3e7faae74195e0c2c7611ac63be34da1',
}
FOUNDATION_INSERT = b'    ".github/scripts/inspect-rust-cross-link.py",\n    ".github/scripts/rust-cross-link.py",\n    ".github/workflows/rust-cross-link.yml",\n'


def verify_rust_preparation(snapshot, evidence):
    """Validate the four exact changed protected files before replaying prior admission."""
    check_source_modes(snapshot)
    previous = snapshot.copy()
    for path, digest in RUST_PREPARATION.items():
        entry = previous.pop(path, None)
        source_require(entry is not None and hashlib.sha256(entry[1]).hexdigest() == digest,
                       'exact-rust-preparation')
    path = '.github/scripts/validate-foundation.py'
    previous[path] = ('100644', snapshot[path][1].replace(FOUNDATION_INSERT, b'', 1))
    verify_current_source(previous, evidence)
    return previous


FOUNDATION_WORKFLOW = '.github/workflows/foundation.yml'
LINUX_STEP = b'      - name: Validate registered Rust cross-link self-tests on Linux\n'
LINUX_FOUNDATION_SHA256 = '6fbb2e48f348a1666dc46ee762ab981a76ac8618c61f5459e5cab6edef840d16'


def registered_snapshot(snapshot):
    """Admit one exact workflow, then replay registration on its original prefix."""
    entry = snapshot.get(FOUNDATION_WORKFLOW)
    source_require(entry is not None and entry[0] == '100644'
                   and hashlib.sha256(entry[1]).hexdigest() == LINUX_FOUNDATION_SHA256,
                   'exact-linux-validation')
    original, marker, _ = entry[1].partition(LINUX_STEP)
    source_require(marker == LINUX_STEP, 'exact-linux-validation')
    return {**snapshot, FOUNDATION_WORKFLOW: ('100644', original)}


def verify_linux_validation(snapshot, evidence):
    return verify_rust_preparation(registered_snapshot(snapshot), evidence)


QUALIFICATION_FILES = {
    '.github/scripts/inspect-rust-cross-link.py': 'a2c54ca41a62762e1dbe6ef51a4fcec05db105f339abed9e0264ed29d346259f',
    '.github/scripts/rust-cross-link.py': '15c7b3adc02ff449c773b471d27580c37e269e8c40bd0dac2615e5d2aa651b2a',
    '.github/workflows/rust-cross-link.yml': '998358102a4bee4030b1fe7841d1c28df68b193d18582d38aebf5d989eb6bb8f',
    '.github/scripts/validate-foundation.py': 'ed40e774d8231d3d427465dcb367953ae5968ccaafb37492b842b6aa844517a9',
    '.github/workflows/foundation.yml': 'b42eea3f8a5032ac3f8291179377006020f66bc621b313ceacfb32dfc144c455',
    '.github/scripts/confinement-qualification.py': '312d857be645c65c291a604aabf2c260da3b845758e8687ebbaaacc6a753eb99',
    '.github/scripts/test-confinement-qualification.py': 'c554fa9afd5b4ee4b5e394023194cad00aabd9e52d19db5830e8f90e5831ab1b',
    '.github/workflows/confinement-qualification.yml': '7b5902134bb50782359f1c63dc7e6a42208696633c9586bfae6aac88ed31e478',
}


def predecessor_for_qualification(snapshot):
    check_source_modes(snapshot)
    previous = snapshot.copy()
    evidence = snapshot['docs/evidence/gate-0-companion-source-controls.md'][1]
    for path, digest in QUALIFICATION_FILES.items():
        entry = previous.pop(path, None)
        source_require(entry is not None and hashlib.sha256(entry[1]).hexdigest() == digest,
                       'exact-confinement-qualification')
        if path in RUST_PREPARATION and path != '.github/scripts/validate-foundation.py':
            # PR 113 preserves all three original new-file patches verbatim.
            marker = b'+++ b/' + path.encode() + b'\n@@ -0,0 +1,'
            source_require(marker in evidence, 'historical-preparation-receipt')
            extent, body = evidence.split(marker, 1)[1].split(b' @@\n', 1)
            count = int(extent)
            rows = body.splitlines(keepends=True)[:count]
            source_require(len(rows) == count and all(line.startswith(b'+') for line in rows),
                           'historical-preparation-receipt')
            previous[path] = ('100644', b''.join(line[1:] for line in rows))
        elif path == '.github/scripts/validate-foundation.py':
            insert = b''.join(b'    "' + name.encode() + b'",\n' for name in QUALIFICATION_FILES
                              if name not in RUST_PREPARATION and name != FOUNDATION_WORKFLOW)
            previous[path] = ('100644', entry[1].replace(insert, b'', 1))
        elif path == FOUNDATION_WORKFLOW:
            previous[path] = ('100644', entry[1].replace(
                b'          python3 -IB .github/scripts/test-confinement-qualification.py\n', b'', 1))
    return previous


def verify_qualification(snapshot, evidence):
    return verify_linux_validation(predecessor_for_qualification(snapshot), evidence)


def qualification_controls(current, evidence):
    verify_qualification(current, evidence)
    for path in QUALIFICATION_FILES:
        removed = current.copy()
        removed.pop(path)
        expect_source_rejection(verify_qualification, removed, evidence, 'exact-confinement-qualification', path)
        expect_source_rejection(verify_qualification, {**current, path: ('100755', current[path][1])},
                                evidence, 'regular-source-modes', path)
    for path, before, after in (
        ('.github/scripts/rust-cross-link.py', b'raise ValueError("confinement-unverified")', b'pass'),
        ('.github/workflows/rust-cross-link.yml', b'run: exit 1', b'run: true'),
        ('.github/workflows/confinement-qualification.yml', b'$GITHUB_REF_PROTECTED', b'true'),
        ('.github/scripts/confinement-qualification.py', b'code == 0 and data', b'data'),
        ('.github/scripts/test-confinement-qualification.py', b'    lock_controls()\n', b''),
    ):
        changed = current[path][1].replace(before, after, 1)
        source_require(changed != current[path][1], 'ineffective-mutation')
        expect_source_rejection(verify_qualification, {**current, path: ('100644', changed)},
                                evidence, 'exact-confinement-qualification', path)
    print('PASS exact confinement source, modes, removed tests, authority, failure and lock mutations')


def preparation_controls():
    current = working_source()
    evidence = (SOURCE_BASE, PROTECTED.copy())
    qualification_controls(current, evidence)
    current = predecessor_for_qualification(current)
    snapshot = registered_snapshot(current)
    verify_linux_validation(current, evidence)
    workflow = current[FOUNDATION_WORKFLOW][1]
    host_test = b'          run_test inspect-rust-cross-link.py --self-test-host-tools\n'
    for label, row in (
        ('step-removed', snapshot[FOUNDATION_WORKFLOW]),
        ('real-fixture-skipped', ('100644', workflow.replace(host_test, b''))),
        ('failure-suppressed', ('100644', workflow.replace(b'exit "$failed"', b'exit 0'))),
        ('unrelated-linker', ('100644', workflow.replace(b'/usr/bin/ld.lld-18', b'/usr/bin/ld'))),
        ('missing-prerequisite-ignored', ('100644', workflow.replace(b'(( missing == 0 ))', b'true'))),
        ('workflow-mode', ('100755', workflow)),
    ):
        expect_source_rejection(verify_linux_validation, {**current, FOUNDATION_WORKFLOW: row},
                                evidence, 'exact-linux-validation', label)
    print('PASS: exact Linux workflow and six validation rejection controls')
    previous = verify_rust_preparation(snapshot, evidence)
    expect_source_rejection(verify_current_source, snapshot, evidence, 'protected-checks', 'unregistered')
    expect_source_rejection(verify_rust_preparation, previous, evidence, 'exact-rust-preparation', 'replay')
    for path in RUST_PREPARATION:
        _, data = snapshot[path]
        for entry, reason in ((('100644', data + b'x'), 'exact-rust-preparation'),
                              (('100755', data), 'regular-source-modes')):
            expect_source_rejection(verify_rust_preparation, {**snapshot, path: entry}, evidence, reason, path)
    extra = {**snapshot, '.github/scripts/extra.py': ('100644', b'')}
    expect_source_rejection(verify_rust_preparation, extra, evidence, 'protected-checks', 'extra-path')
    print('PASS: exact dormant preparation transition and rejection controls')


def previous_for_audit():
    return verify_qualification(working_source(), (SOURCE_BASE, PROTECTED.copy()))


def check_adr_worktree(file):
    """Git modes cannot represent hardlinks or Windows directory reparse points."""
    for path in (file, *file.parents):
        if path == ROOT:
            break
        info = path.lstat()
        source_require(not stat.S_ISLNK(info.st_mode)
                       and not getattr(info, 'st_file_attributes', 0) & 0x400
                       and (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                            if path == file else stat.S_ISDIR(info.st_mode)),
                       'adr-working-type')


def committed_source(ref):
    # Resolve to a commit before using a ref in subsequent plumbing commands.
    commit = git_source('rev-parse', '--verify', '--end-of-options', ref + '^{commit}').decode().strip()
    rows = git_source('ls-tree', '-rz', '--full-tree', commit).split(b'\0')
    entries = []
    for row in filter(None, rows):
        meta, path = row.split(b'\t', 1)
        mode, kind, oid = meta.decode().split()
        source_require(kind == 'blob', 'unsupported-git-entry')
        entries.append((path.decode('utf-8'), mode, oid))
    # One bounded batch; no fetch, checkout, filters, Gradle or filesystem writes.
    result = subprocess.run(['git', 'cat-file', '--batch'], cwd=ROOT,
                            input=''.join(oid + '\n' for _, _, oid in entries).encode(),
                            capture_output=True, check=True, timeout=60).stdout
    snapshot, offset = {}, 0
    for path, mode, oid in entries:
        end = result.index(b'\n', offset)
        header = result[offset:end].split()
        source_require(len(header) == 3 and header[:2] == [oid.encode(), b'blob'], 'git-blob-receipt')
        size = int(header[2]); offset = end + 1
        data = result[offset:offset + size]; offset += size
        source_require(len(data) == size and result[offset:offset + 1] == b'\n'
                       and path not in snapshot, 'git-blob-extent')
        offset += 1
        snapshot[path] = (mode, data)
    source_require(offset == len(result), 'git-batch-extent')
    return snapshot


def working_source():
    """Tracked and nonignored new files, without opening ignored/private assets."""
    snapshot = {}
    for row in filter(None, git_source('ls-files', '--stage', '-z').split(b'\0')):
        meta, path = row.split(b'\t', 1)
        mode, _, stage = meta.decode().split()
        source_require(stage == '0', 'unmerged-source')
        snapshot[path.decode('utf-8')] = (mode, b'')
    for path in filter(None, git_source('ls-files', '--others', '--exclude-standard', '-z').split(b'\0')):
        snapshot[path.decode('utf-8')] = ('100644', b'')
    for path, (mode, _) in snapshot.copy().items():
        file = ROOT / path
        if path in (ADR_PATH, DIAGNOSTIC_ADR, BINDING_ADR):
            check_adr_worktree(file)
        source_require(not file.is_symlink() and file.is_file(), 'nonregular-working-source')
        # POSIX executable worktree changes must be caught before staging too.
        if os.name != 'nt' and file.stat().st_mode & 0o111:
            mode = '100755'
        snapshot[path] = (mode, file.read_bytes())
    return snapshot


def verify_readme_update():
    """Audit the exact one-file transition; never derive new accepted pins."""
    source_require(git_source('rev-parse', README_UPDATE_COMMIT + '^').decode().strip()
                   == README_UPDATE_PARENT, 'readme-update-parent')
    baseline = committed_source(SOURCE_BASE)
    parent = committed_source(README_UPDATE_PARENT)
    updated = committed_source(README_UPDATE_COMMIT)
    for snapshot in (baseline, parent, updated):
        check_source_modes(snapshot)
    source_require(protected_evidence(baseline) == PROTECTED
                   and baseline[BUILD_PATH][1] == BASE_BUILD, 'readme-historical-baseline')
    source_require(parent.keys() == updated.keys()
                   and [p for p in parent if parent[p] != updated[p]] == ['README.md']
                   and parent['README.md'] == baseline['README.md'], 'readme-only-transition')
    source_require(hashlib.sha256(updated['README.md'][1]).hexdigest()
                   == README_UPDATE_SHA256, 'readme-update-bytes')
    only_readme = baseline.copy()
    only_readme['README.md'] = updated['README.md']
    expected = dict(PROTECTED, governance=README_UPDATE_GOVERNANCE)
    source_require(protected_evidence(only_readme) == expected
                   and protected_evidence(updated) == expected, 'readme-update-protected-evidence')
    for snapshot in (parent, updated):
        verify_companion_delta(snapshot, (SOURCE_BASE, PROTECTED.copy()))
    print('PASS: exact reviewed README-only Git transition; immutable historical baseline preserved')


def expect_source_rejection(verifier, snapshot, evidence, code, name):
    try:
        verifier(snapshot, evidence)
    except SourceRejection as failure:
        require(str(failure) == code, 'wrong source rejection: ' + name)
    else:
        raise AssertionError('negative accepted: ' + name)


def detector_removed(detector, verifier_function=verify_companion_delta):
    """Compile a real detector-body deletion, not a mocked success/exception."""
    node = ast.parse(inspect.getsource(globals()[detector])).body[0]
    node.body = [ast.Pass()]
    verifier = ast.parse(inspect.getsource(verifier_function)).body[0]
    module = ast.fix_missing_locations(ast.Module(body=[node, verifier], type_ignores=[]))
    namespace = globals().copy()
    exec(compile(module, '<source-detector-removal>', 'exec'), namespace)
    return namespace[verifier_function.__name__]


def source_cli_tests(snapshot):
    """Real subprocess/Git fixture; no baseline history or active module edits."""
    with tempfile.TemporaryDirectory(prefix='pdva-source-fixture-') as temp:
        root = Path(temp)
        subprocess.run(['git', 'init', '--quiet', str(root)], check=True,
                       capture_output=True, timeout=30)
        stream = bytearray(b'commit refs/heads/fixture\n'
                           b'committer Source Fixture <fixture@example.invalid> 0 +0000\n'
                           b'data 7\nfixture\n')
        for path, (mode, data) in sorted(snapshot.items()):
            stream.extend(f'M {mode} inline {json.dumps(path)}\ndata {len(data)}\n'.encode())
            stream.extend(data + b'\n')
        stream.extend(b'\ndone\n')
        subprocess.run(['git', 'fast-import', '--quiet', '--done'], cwd=root,
                       input=bytes(stream), check=True, capture_output=True, timeout=30)
        # Only this reviewed Python file is written to the fixture worktree.
        # The proposed module remains a disposable Git blob, never a build input.
        script = root / '.github/scripts/test-memory-diagnostic.py'
        script.parent.mkdir(parents=True)
        script.write_bytes(snapshot['.github/scripts/test-memory-diagnostic.py'][1])
        result = subprocess.run([sys.executable, str(script), '--check-source-ref', 'refs/heads/fixture'],
                                capture_output=True, text=True, timeout=30)
        require(result.returncode == 0 and not result.stderr and result.stdout.startswith(
            'PASS: exact proposed source delta only;'), 'isolated Git proposal CLI')
        result = subprocess.run([sys.executable, str(script), '--verify-source-baseline'],
                                capture_output=True, text=True, timeout=30)
        require(result.returncode == 1 and not result.stdout and 'CalledProcessError' in result.stderr
                and 'exit status 128' in result.stderr and 'rev-parse' in result.stderr,
                'missing exact Git baseline must reject recomputation')
    print('PASS: real isolated Git proposal CLI; missing exact baseline rejected at Git resolution')


def companion_source_tests():
    current = previous_for_audit()
    evidence = (SOURCE_BASE, PROTECTED.copy())
    verify_current_source(current, evidence)
    positive = current.copy()
    # Test the historical contract separately after checking the whole current
    # source. The new ADR is not admitted by this historical verifier.
    del positive[ADR_PATH]
    del positive[DIAGNOSTIC_ADR]
    del positive[BINDING_ADR]
    verify_companion_delta(positive, evidence)
    # A shallow CI checkout needs no baseline fetch. The explicit
    # --verify-source-baseline procedure independently recomputes this receipt
    # from the exact Git object and fails if that object is unavailable.
    cases = []

    def add(name, path, data, code, detector, mode='100644'):
        changed = positive.copy()
        changed[path] = (mode, data)
        require(changed != positive, 'ineffective fixture: ' + name)
        cases.append((name, changed, evidence, code, detector))

    def change(name, path, old, new, code, detector):
        data = positive[path][1]
        require(data.count(old) == 1, 'unique fixture anchor: ' + name)
        add(name, path, data.replace(old, new), code, detector)

    for name, old, new in (
        ('missing-setting', METADATA_LINES, b''),
        ('duplicate-setting', METADATA_LINES, METADATA_LINES * 2),
        ('true-setting', b'includeInApk = false', b'includeInApk = true'),
        ('bundle-opt-out', b'includeInApk = false', b'includeInApk = false\n        includeInBundle = false'),
        ('enable-debug', b'variant.enable = false', b'variant.enable = true'),
        ('compile-api', b'compileSdk 37', b'compileSdk 36'),
        ('minimum-api', b'minSdk 37', b'minSdk 36'),
        ('target-api', b'targetSdk 37', b'targetSdk 36'),
        ('namespace', b"namespace 'org.pdva.memorydiagnostic'", b"namespace 'org.pdva.other'"),
        ('identity', b"applicationId 'org.pdva.memorydiagnostic'", b"applicationId 'org.pdva.other'"),
        ('version-code', b'versionCode 1', b'versionCode 2'),
        ('version-name', b"versionName '0.1-diagnostic'", b"versionName 'production'"),
        ('debuggable-release', b'debuggable false', b'debuggable true'),
        ('minified-release', b'minifyEnabled false', b'minifyEnabled true'),
        ('signed-release', b'release { signingConfig null;', b'release { signingConfig signingConfigs.debug;'),
        ('signed-debug', b'debug { signingConfig null }', b'debug { signingConfig signingConfigs.debug }'),
        ('build-type', b'    buildTypes {', b'    buildTypes {\n        production {}'),
        ('flavor', b'    defaultConfig {', b'    productFlavors { other {} }\n    defaultConfig {'),
        ('test-apk', b'    defaultConfig {', b'    testBuildType "release"\n    defaultConfig {'),
        ('wrong-dsl-location', b'    compileSdk 37\n' + METADATA_LINES,
         METADATA_LINES + b'    compileSdk 37\n'),
        ('CRLF-drift', b'plugins { id \'com.android.application\' }\n', b'plugins { id \'com.android.application\' }\r\n'),
    ):
        change(name, BUILD_PATH, old, new, 'exact-companion-delta', 'check_metadata_delta')
    for name, extra in (
        ('plugin-hook', b"apply plugin: 'unreviewed'\n"),
        ('packaging-hook', b'afterEvaluate { android.dependenciesInfo.includeInApk = true }\n'),
        ('distribution', b"tasks.register('publishRelease') {}\n"),
        ('dependency', b"dependencies { implementation 'example:unreviewed:1' }\n"),
        ('native-build', b'android { externalNativeBuild { cmake {} } }\n'),
    ):
        add(name, BUILD_PATH, PROPOSED_BUILD + extra, 'exact-companion-delta', 'check_metadata_delta')

    host = 'android/gate0-harness/build.gradle'
    java = 'android/memory-diagnostic/src/main/java/org/pdva/memorydiagnostic/'
    mutations = [
        ('host-opt-out', host, b'android {', b'android {\n' + METADATA_LINES),
        ('root-opt-out', 'android/build.gradle', b'apply false }',
         b'apply false }\nsubprojects { afterEvaluate { android.dependenciesInfo.includeInApk = false } }'),
        ('global-setting', 'android/gradle.properties', b'android.useAndroidX=false',
         b'android.useAndroidX=false\nandroid.dependenciesInfo.includeInApk=false'),
        ('execution-lock', 'android/gate0-harness/src/main/java/org/pdva/gate0/Session.java',
         b'throw new SecurityException("research_execution_disabled");', b'return;'),
        ('close-cleanup', java + 'Experiment.java', b'ops.close();', b''),
        ('rx-cleanup', java + 'Experiment.java', b'ops.unmapRX(size);', b''),
        ('rw-cleanup', java + 'Experiment.java', b'ops.unmapRW(size);', b''),
        ('runtime-api', java + 'Experiment.java', b'ops.api() != 37', b'ops.api() != 36'),
        ('attempt-reset', java + 'Attempt.java', b'consumed = true;\n        try', b'consumed = false;\n        try'),
        ('network', java + 'AndroidOps.java', b'import java.io.FileDescriptor;',
         b'import java.io.FileDescriptor;\nimport java.net.Socket;'),
        ('jni', java + 'AndroidOps.java', b'private FileDescriptor fd;', b'private FileDescriptor fd;\n    native void launch();'),
        ('permission', 'android/memory-diagnostic/src/main/AndroidManifest.xml', b'    <application ',
         b'    <uses-permission android:name="android.permission.INTERNET"/>\n    <application '),
        ('check-skip', '.github/workflows/android-harness.yml', b'  android:\n', b'  android:\n    if: false\n'),
        ('failure-suppression', '.github/workflows/android-harness.yml', b'  android:\n',
         b'  android:\n    continue-on-error: true\n'),
        ('trigger-filter', '.github/workflows/android-harness.yml', b'  pull_request:\n',
         b'  pull_request:\n    branches: [never]\n'),
        ('check-deletion', '.github/workflows/foundation.yml', b'          python3 .github/scripts/test-memory-diagnostic.py\n', b''),
        ('expected-failure-conversion', '.github/workflows/foundation.yml',
         b'          python3 .github/scripts/test-memory-diagnostic.py\n',
         b'          python3 .github/scripts/test-memory-diagnostic.py || true\n'),
        ('passing-wrapper', '.github/workflows/foundation.yml',
         b'          python3 .github/scripts/test-memory-diagnostic.py\n', b'          echo PASS\n'),
    ]
    for name, path, old, new in mutations:
        change(name, path, old, new, 'protected-' + protected_group(path), 'check_protected_source')
    for name, path, data in (
        ('new-native-payload', 'android/memory-diagnostic/src/main/jni/payload.c', b'void payload(void) {}\n'),
        ('new-publish-workflow', '.github/workflows/publish.yml', b'name: unauthorized\n'),
        ('unknown-scope', 'unreviewed.txt', b'unreviewed\n'),
        ('comparator-exclusion', '.github/scripts/unreviewed-comparator.py', b'print("PASS")\n'),
    ):
        add(name, path, data, 'protected-' + protected_group(path), 'check_protected_source')
    for mode in ('100755', '120000', '160000'):
        add('mode-' + mode, BUILD_PATH, PROPOSED_BUILD, 'regular-source-modes', 'check_source_modes', mode)
    for path in (host, 'docs/requirements.md'):
        changed = positive.copy(); del changed[path]
        cases.append(('deleted-' + protected_group(path), changed, evidence,
                      'protected-' + protected_group(path), 'check_protected_source'))
    changed = positive.copy(); del changed[BUILD_PATH]
    cases.append(('missing-module', changed, evidence, 'exact-companion-delta', 'check_metadata_delta'))
    for path in REVIEWED_FILES:
        changed = positive.copy(); del changed[path]
        cases.append(('missing-review-file-' + path, changed, evidence,
                      'reviewed-file-inventory', 'check_review_scope'))
    for name, bad_evidence in (('missing-baseline', None), ('wrong-baseline', ('unknown', PROTECTED)),
                               ('incomplete-baseline', (SOURCE_BASE, {}))):
        cases.append((name, positive, bad_evidence, 'baseline-evidence', 'check_baseline'))

    mutants = {detector: detector_removed(detector) for *_, detector in cases}
    for mutant in mutants.values():
        mutant(positive, evidence)
    for name, snapshot, receipt, code, detector in cases:
        expect_source_rejection(verify_companion_delta, snapshot, receipt, code, name)
        # The same defective input must now be admitted, and its negative
        # assertion must fail specifically because it was accepted. Any other
        # exception, wrong detector, parse/compile error or timeout fails the run.
        mutant = mutants[detector]
        mutant(snapshot, receipt)
        try:
            expect_source_rejection(mutant, snapshot, receipt, code, name)
        except AssertionError as failure:
            require(type(failure) is AssertionError and str(failure) == 'negative accepted: ' + name,
                    'wrong detector-removal outcome: ' + name)
        else:
            raise AssertionError('ineffective detector-removal assertion: ' + name)
    print(f'PASS: exact active companion delta; {len(cases)} specific negatives; '
          f'{len(cases)} detector-removal assertion failures ({len(mutants)} detector bodies)')
    source_cli_tests(working_source())


def readme_update_tests():
    positive = previous_for_audit()
    evidence = (SOURCE_BASE, PROTECTED.copy())
    verify_current_source(positive, evidence)
    del positive[ADR_PATH]  # Historical README contract, not current admission.
    del positive[DIAGNOSTIC_ADR]
    del positive[BINDING_ADR]
    require(hashlib.sha256(positive['README.md'][1]).hexdigest() == README_UPDATE_SHA256,
            'actual integrated README must match reviewed update')
    verify_companion_delta(positive, evidence)
    require(protected_evidence(positive)['governance'] == README_UPDATE_GOVERNANCE,
            'complete updated governance remains pinned')
    cases = []
    for name, path in (
        ('altered-readme', 'README.md'), ('unrelated-governance', 'docs/governance.md'),
        ('requirements', 'docs/requirements.md'),
        ('adr', 'docs/decisions/ADR-0003-host-apk-dependency-metadata-and-reproducibility-evidence.md'),
        ('security', 'docs/security-boundaries.md'), ('host', 'android/gate0-harness/build.gradle'),
        ('lock', 'android/gate0-harness/src/main/java/org/pdva/gate0/Session.java'),
        ('dependencies', 'android/gradle/verification-metadata.xml')):
        changed = positive.copy()
        mode, data = changed[path]
        changed[path] = (mode, data + b'\n')  # even one extra byte is unauthorized
        cases.append((name, changed, 'protected-' + protected_group(path), 'check_protected_source'))
    missing = positive.copy(); del missing['README.md']
    cases.append(('missing-readme', missing, 'protected-governance', 'check_protected_source'))
    renamed = positive.copy(); renamed['README-renamed.md'] = renamed.pop('README.md')
    cases.append(('renamed-readme', renamed, 'protected-governance', 'check_protected_source'))
    mode = positive.copy(); mode['README.md'] = ('100755', mode['README.md'][1])
    cases.append(('readme-mode', mode, 'regular-source-modes', 'check_source_modes'))
    mutants = {detector: detector_removed(detector) for *_, detector in cases}
    for mutant in mutants.values():
        mutant(positive, evidence)
    for name, snapshot, code, detector in cases:
        expect_source_rejection(verify_companion_delta, snapshot, evidence, code, name)
        mutant = mutants[detector]
        mutant(snapshot, evidence)
        try:
            expect_source_rejection(mutant, snapshot, evidence, code, name)
        except AssertionError as failure:
            require(type(failure) is AssertionError and str(failure) == 'negative accepted: ' + name,
                    'wrong README detector-removal outcome')
        else:
            raise AssertionError('ineffective README detector-removal assertion')
    print('PASS: exact integrated README; 11 negatives / 11 effective detector-removal assertions')


def check_adr_prior(snapshot, identity):
    source_require(identity == ADR_PRIOR_COMMIT, 'adr-prior-identity')
    source_require(ADR_PATH not in snapshot and hashlib.sha256(
        snapshot['.github/scripts/test-memory-diagnostic.py'][1]).hexdigest()
        == ADR_PRIOR_CHECKER_SHA256, 'adr-prior-checker')
    verify_companion_delta(snapshot, (SOURCE_BASE, PROTECTED.copy()))
    check_current_readme(snapshot)


def verify_adr_update():
    """Recompute immutable prior and new exact addition, without candidate pins."""
    verify_readme_update()
    prior = committed_source(ADR_PRIOR_COMMIT)
    check_adr_prior(prior, ADR_PRIOR_COMMIT)
    current = committed_source(MERGE_POLICY_PRIOR)
    evidence = (SOURCE_BASE, PROTECTED.copy())
    verify_original_adr_source(current, evidence)
    source_require(current.keys() == prior.keys() | {ADR_PATH}
                   and all(current[p] == prior[p] for p in prior if p not in REVIEWED_FILES),
                   'adr-only-transition')
    # Replay the immutable original checker, not a candidate-supplied verifier.
    namespace = {'__file__': str(Path(__file__)), '__name__': 'historical_checker'}
    exec(compile(prior['.github/scripts/test-memory-diagnostic.py'][1],
                 '<immutable-prior-checker>', 'exec'), namespace)
    namespace['verify_companion_delta'](prior, evidence)
    try:
        namespace['verify_companion_delta'](current, evidence)
    except namespace['SourceRejection'] as failure:
        source_require(str(failure) == 'protected-governance', 'old-checker-replay-reason')
    else:
        raise AssertionError('old checker silently admitted current ADR')
    expect_source_rejection(verify_original_adr_source, prior, evidence,
                            'exact-adr-addition', 'old-source-replay')
    old_readme = current.copy()
    old_readme['README.md'] = committed_source(SOURCE_BASE)['README.md']
    expect_source_rejection(verify_original_adr_source, old_readme, evidence,
                            'current-readme', 'historical-readme-replay')
    mutant = detector_removed('check_current_readme', verify_original_adr_source)
    mutant(old_readme, evidence)
    try:
        expect_source_rejection(mutant, old_readme, evidence,
                                'current-readme', 'historical-readme-replay')
    except AssertionError as failure:
        require(type(failure) is AssertionError
                and str(failure) == 'negative accepted: historical-readme-replay',
                'wrong current README removal outcome')
    else:
        raise AssertionError('ineffective current README removal')
    rejected_proposal = prior.copy()
    rejected_proposal[ADR_PATH] = ('100644',
        b'# ADR-0005: Interim main branch protection\n\nOwner direction selected 2026-11-17; activation blocked.\n')
    source_require(protected_evidence(rejected_proposal)['governance'] == (
        110, '3301f6b70ca16b313b74eddef38848fc4f733aef8a75c6e0d6e959c712ff7838'),
        'historical-rejection-receipt')
    expect_source_rejection(verify_companion_delta, rejected_proposal, evidence,
                            'protected-governance', 'stage-1-proposal')
    expect_source_rejection(verify_original_adr_source, rejected_proposal, evidence,
                            'exact-adr-addition', 'stage-1-proposal-current')
    print('PASS: immutable prior checker/source, historical README and exact ADR transition; '
          'old checker rejects new source; current checker rejects old source')


def verify_merge_policy_update():
    verify_adr_update()
    prior = committed_source(MERGE_POLICY_PRIOR)
    current = previous_for_audit()
    evidence = (SOURCE_BASE, PROTECTED.copy())
    checker = prior['.github/scripts/test-memory-diagnostic.py']
    source_require(checker[0] == '100644' and hashlib.sha256(checker[1]).hexdigest()
                   == MERGE_POLICY_PRIOR_CHECKER, 'merge-policy-prior-checker')
    # The original detector-removal tests inspect their own source file.
    with tempfile.TemporaryDirectory(prefix='pdva-policy-audit-') as temp:
        original = Path(temp) / 'prior_checker.py'
        original.write_bytes(checker[1])
        namespace = {'__file__': __file__, '__name__': 'prior_policy_checker'}
        exec(compile(checker[1], str(original), 'exec'), namespace)
        namespace['working_source'] = lambda: prior.copy()
        namespace['adr_update_tests']()
        namespace['verify_current_source'](prior, evidence)
        namespace['expect_source_rejection'](namespace['verify_current_source'], current, evidence,
                                             'exact-adr-addition', 'superseding-policy')
    verify_current_source(current, evidence)
    expect_source_rejection(verify_current_source, prior, evidence,
                            'exact-merge-policy', 'three-method-policy-replay')
    # Isolate the ADR-0005 detector while satisfying the later ADR-0006 check.
    detector_removed('check_merge_policy', verify_current_source)(
        {**prior, DIAGNOSTIC_ADR: current[DIAGNOSTIC_ADR], BINDING_ADR: current[BINDING_ADR]}, evidence)
    del current[BINDING_ADR]
    del current[DIAGNOSTIC_ADR]  # Already checked above. Compare the historical transition.
    source_require(current.keys() == prior.keys() and all(
        current[path] == prior[path] for path in prior if path not in REVIEWED_FILES | {ADR_PATH}),
        'merge-policy-transition-scope')
    print('PASS: immutable three-method source and checker; mutually exclusive policy states')


def adr_update_tests():
    from unittest.mock import patch
    current = previous_for_audit()
    evidence = (SOURCE_BASE, PROTECTED.copy())
    verify_current_source(current, evidence)
    historical = current.copy(); del historical[ADR_PATH]
    del historical[DIAGNOSTIC_ADR]
    del historical[BINDING_ADR]
    verify_companion_delta(historical, evidence)
    expect_source_rejection(verify_companion_delta, current, evidence,
                            'protected-governance', 'historical-extra-ADR')
    cases = []
    def add(name, snapshot, code, detector, receipt=evidence):
        cases.append((name, snapshot, receipt, code, detector))
    for name, raw in (('changed', current[ADR_PATH][1] + b'\n'), ('substituted', b'other ADR\n')):
        changed = current.copy(); changed[ADR_PATH] = ('100644', raw)
        add(name, changed, 'exact-merge-policy', 'check_merge_policy')
    add('deleted', {**historical, DIAGNOSTIC_ADR: current[DIAGNOSTIC_ADR], BINDING_ADR: current[BINDING_ADR]},
        'exact-merge-policy', 'check_merge_policy')
    before_binding = current.copy()
    binding_mode, binding_bytes = before_binding.pop(BINDING_ADR)
    add('missing-binding', before_binding, 'exact-source-binding-adr', 'check_binding_adr')
    add('changed-binding', {**current, BINDING_ADR: (binding_mode, binding_bytes + b'\n')},
        'exact-source-binding-adr', 'check_binding_adr')
    expect_source_rejection(verify_current_source,
                            {**before_binding, BINDING_ADR + '.renamed': (binding_mode, binding_bytes)},
                            evidence, 'exact-source-binding-adr', 'renamed-binding')
    check_build_identity(BUILD_CHECKOUT, BUILD_TREE, ANDROID_TREE)
    for index in range(3):
        identity = [BUILD_CHECKOUT, BUILD_TREE, ANDROID_TREE]
        identity[index] = '0' * 40
        try:
            check_build_identity(*identity)
        except SourceRejection as failure:
            require(str(failure) == 'exact-prospective-checkout', 'wrong build identity rejection')
        else:
            raise AssertionError('substituted build identity admitted')
    predecessor = current.copy()
    mode, text = predecessor.pop(DIAGNOSTIC_ADR)
    add('missing-diagnostic-adr', predecessor, 'exact-diagnostic-adr', 'check_diagnostic_adr')
    add('altered-diagnostic-adr', {**current, DIAGNOSTIC_ADR: (mode, text + b'\n')},
        'exact-diagnostic-adr', 'check_diagnostic_adr')
    renamed_diagnostic = {**predecessor, DIAGNOSTIC_ADR + '.renamed': (mode, text)}
    expect_source_rejection(verify_current_source, renamed_diagnostic, evidence,
                            'exact-diagnostic-adr', 'renamed-diagnostic-adr')
    for mode in ('100755', '120000', '160000', '040000'):
        changed = current.copy(); changed[ADR_PATH] = (mode, changed[ADR_PATH][1])
        # Both layers reject mode drift. Test each detector directly below.
        expect_source_rejection(verify_current_source, changed, evidence,
                                'regular-source-modes', 'adr-mode-' + mode)
    renamed = historical.copy(); renamed[ADR_PATH + '.renamed'] = current[ADR_PATH]
    expect_source_rejection(verify_current_source, renamed, evidence,
                            'exact-merge-policy', 'renamed-adr')
    for path in ('docs/decisions/ADR-0006-unreviewed.md', 'docs/unreviewed.md'):
        changed = current.copy(); changed[path] = ('100644', b'unreviewed\n')
        add('extra-' + path, changed, 'protected-governance', 'check_protected_source')
    # Every protected group, plus all existing governance files, is exercised
    # through current admission, not only the historical projected fixture.
    protected = [p for p in historical if p not in REVIEWED_FILES and p != BUILD_PATH]
    representatives = {}
    for path in protected:
        representatives.setdefault(protected_group(path), path)
    paths = {p for p in protected if protected_group(p) == 'governance'} | set(representatives.values())
    for path in sorted(paths - {'README.md'}):
        changed = current.copy(); mode, raw = changed[path]
        changed[path] = (mode, raw + b'\n')
        add('changed-' + path, changed, 'protected-' + protected_group(path), 'check_protected_source')
    for receipt in (None, ('unknown', PROTECTED), (ADR_PRIOR_COMMIT, PROTECTED),
                    (SOURCE_BASE, protected_evidence(current))):
        add('candidate-baseline-' + str(len(cases)), current, 'baseline-evidence',
            'check_baseline', receipt)
    mutants = {detector: detector_removed(detector, verify_current_source) for *_, detector in cases}
    for name, snapshot, receipt, code, detector in cases:
        expect_source_rejection(verify_current_source, snapshot, receipt, code, name)
        mutant = mutants[detector]
        mutant(snapshot, receipt)
        try:
            expect_source_rejection(mutant, snapshot, receipt, code, name)
        except AssertionError as failure:
            require(type(failure) is AssertionError and str(failure) == 'negative accepted: ' + name,
                    'wrong ADR detector-removal outcome')
        else:
            raise AssertionError('ineffective ADR detector removal')

    def layer_removal(detector, arguments, code):
        original = globals()[detector]
        def reject(fn):
            try:
                fn(*arguments)
            except SourceRejection as failure:
                require(str(failure) == code, 'wrong ADR layer rejection')
            else:
                raise AssertionError('ADR layer negative accepted')
        reject(original)
        node = ast.parse(inspect.getsource(original)).body[0]; node.body = [ast.Pass()]
        namespace = globals().copy()
        exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])),
                     '<adr-layer-removal>', 'exec'), namespace)
        mutant = namespace[detector]
        mutant(*arguments)
        try:
            reject(mutant)
        except AssertionError as failure:
            require(type(failure) is AssertionError and str(failure) == 'ADR layer negative accepted',
                    'wrong ADR layer removal failure')
        else:
            raise AssertionError('ineffective ADR layer removal')

    for mode in ('100755', '120000', '160000', '040000'):
        changed = current.copy(); changed[ADR_PATH] = (mode, changed[ADR_PATH][1])
        layer_removal('check_source_modes', (changed,), 'regular-source-modes')
        layer_removal('check_merge_policy', (changed,), 'exact-merge-policy')
        changed = current.copy(); changed[DIAGNOSTIC_ADR] = (mode, current[DIAGNOSTIC_ADR][1])
        expect_source_rejection(verify_current_source, changed, evidence,
                                'regular-source-modes', 'diagnostic-adr-mode-' + mode)
        layer_removal('check_diagnostic_adr', (changed,), 'exact-diagnostic-adr')
        changed = {**current, BINDING_ADR: (mode, binding_bytes)}
        expect_source_rejection(verify_current_source, changed, evidence,
                                'regular-source-modes', 'binding-mode-' + mode)
        layer_removal('check_binding_adr', (changed,), 'exact-source-binding-adr')
    for path in ('README.md', ADR_PATH):
        changed = current.copy(); del changed[path]
        detector, code = ('check_current_readme', 'current-readme') if path == 'README.md' else (
            'check_merge_policy', 'exact-merge-policy')
        layer_removal(detector, (changed,), code)
    changed = current.copy(); changed['README.md'] = ('100644', b'old or changed README\n')
    layer_removal('check_current_readme', (changed,), 'current-readme')
    layer_removal('check_adr_prior', (historical, 'candidate-selected'), 'adr-prior-identity')
    layer_removal('check_adr_prior', (historical, ADR_PRIOR_COMMIT), 'adr-prior-checker')
    # Real disposable filesystem; no privileges, active files or private inputs.
    with tempfile.TemporaryDirectory(prefix='pdva-adr-types-') as temp:
        root = Path(temp)
        file = root / ADR_PATH
        file.parent.mkdir(parents=True)
        file.write_bytes(current[ADR_PATH][1])
        with patch.dict(globals(), ROOT=root):
            check_adr_worktree(file)
            file.unlink(); file.mkdir()
            layer_removal('check_adr_worktree', (file,), 'adr-working-type')
            file.rmdir()
            target = root / 'target'; target.write_bytes(current[ADR_PATH][1])
            os.link(target, file)
            layer_removal('check_adr_worktree', (file,), 'adr-working-type')
            file.unlink()
            if os.name != 'nt':
                file.symlink_to(target)
                layer_removal('check_adr_worktree', (file,), 'adr-working-type')
                file.unlink()
            else:
                file.write_bytes(current[ADR_PATH][1])
                original = Path.lstat
                class Reparse:
                    st_mode = stat.S_IFDIR
                    st_file_attributes = 0x400
                with patch.object(Path, 'lstat', lambda p: Reparse() if p == file.parent else original(p)):
                    layer_removal('check_adr_worktree', (file,), 'adr-working-type')
    print(f'PASS: current ADR admission; {len(cases)} specific negatives/effective removals; '
          'mode, prior-identity, README and filesystem layer removals; historical rejection retained')


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def manifest_policy(root, packaged=False):
    require(root.tag == 'manifest', 'manifest root')
    require(NS + 'sharedUserId' not in root.attrib, 'no shared identity')
    require(set(child.tag for child in root) <= {'application', 'uses-sdk'}, 'no permissions/components')
    apps = root.findall('application')
    require(len(apps) == 1, 'one application')
    app = apps[0]
    require(app.get(NS + 'debuggable', 'false') == 'false'
            and app.get(NS + 'testOnly', 'false') == 'false', 'release-equivalent package')
    require(not any(NS + name in app.attrib for name in ('process', 'persistent', 'sharedUserId', 'manageSpaceActivity')),
            'no extra application authority')
    require(app.get(NS + 'allowBackup') == 'false', 'backup disabled')
    require(app.get(NS + 'usesCleartextTraffic') == 'false', 'cleartext disabled')
    require(app.get(NS + 'fullBackupContent') == 'false', 'full backup disabled')
    require(app.get(NS + 'dataExtractionRules', '').startswith('@'), 'explicit extraction rules')
    require([c.tag for c in app] == ['activity'], 'one Activity only')
    activity = app[0]
    require(activity.get(NS + 'name') in {'.MainActivity', 'org.pdva.memorydiagnostic.MainActivity'}, 'Activity identity')
    require(activity.get(NS + 'exported') == 'true' and NS + 'process' not in activity.attrib, 'ordinary launcher')
    require([c.tag for c in activity] == ['intent-filter'], 'only launcher intent')
    require([(c.tag, c.get(NS + 'name')) for c in activity[0]] == [
        ('action', 'android.intent.action.MAIN'), ('category', 'android.intent.category.LAUNCHER')], 'launcher only')
    if packaged:
        require(root.get('package') == 'org.pdva.memorydiagnostic', 'package identity')
        require(root.get(NS + 'versionCode') == '1' and root.get(NS + 'versionName') == '0.1-diagnostic', 'package version')
        sdk = root.find('uses-sdk')
        require(sdk is not None and sdk.get(NS + 'targetSdkVersion') == '37'
                and sdk.get(NS + 'minSdkVersion') == '37', 'packaged SDK')


def source_policy(adapter=None, manifest=None):
    manifest_policy(ET.fromstring(manifest or (MODULE / 'src/main/AndroidManifest.xml').read_text()))
    texts = {p.name: p.read_text() for p in JAVA.glob('*.java')}
    if adapter is not None:
        texts['AndroidOps.java'] = adapter
    require(set(texts) == {'Experiment.java', 'Attempt.java', 'AndroidOps.java', 'MainActivity.java'}, 'source inventory')
    all_text = '\n'.join(texts.values())
    for forbidden in ('java.net', 'android.net', 'System.load', 'Runtime.getRuntime', 'ProcessBuilder',
                      'Thread(', 'Executor', 'Worker', 'native ', 'reflect', 'Unsafe', 'WebView',
                      'android.util.Log', 'printStackTrace', 'getMessage()', 'MAP_FIXED', 'mprotect'):
        require(forbidden not in all_text, 'prohibited source capability: ' + forbidden)
    adapter = texts['AndroidOps.java']
    calls = re.findall(r'Os\.(\w+)\(', adapter)
    require(calls == ['sysconf', 'memfd_create', 'ftruncate', 'mmap', 'mmap', 'munmap', 'munmap', 'close'], 'exact syscall adapter')
    maps = re.findall(r'Os\.mmap\((.*?)\);', adapter, re.S)
    expected = [f'0, size, OsConstants.PROT_READ | OsConstants.PROT_{kind}, OsConstants.MAP_SHARED, fd, 0'
                for kind in ('WRITE', 'EXEC')]
    require([' '.join(s.split()) for s in maps] == expected, 'bounded split RW/RX mappings')
    require('Os.memfd_create("pdva-diagnostic", OsConstants.MFD_CLOEXEC)' in adapter, 'fixed anonymous allocation')
    require('Os.ftruncate(fd, size)' in adapter, 'one-page backing')
    activity = texts['MainActivity.java']
    require(activity.count('attempt.activate(') == 1 and
            activity.index('setOnClickListener') < activity.index('attempt.activate('), 'explicit initiation')
    require('state != null' in activity and 'button.setEnabled(false)' in activity, 'recreation/repetition guard')
    require('putBoolean("started", true).commit()' in activity, 'synchronous durable marker')
    build = (MODULE / 'build.gradle').read_text()
    require(build.count('signingConfig null') == 2 and 'signingConfigs.' not in build, 'unsigned variants only')
    require("withBuildType('debug')" in build and 'variant.enable = false' in build, 'release-only module')
    require('dependencies {' not in build and 'externalNativeBuild' not in build, 'no native/runtime dependencies')
    files = [p for p in (MODULE / 'src/main').rglob('*') if p.is_file()]
    require(len(files) == 6, 'no payloads/resources beyond reviewed source')
    extraction_policy(ET.parse(MODULE / 'src/main/res/xml/data_extraction_rules.xml').getroot())


def extraction_policy(root):
    require(root.tag == 'data-extraction-rules' and [c.tag for c in root] == ['cloud-backup', 'device-transfer'],
            'backup and transfer rules')
    domains = {'root', 'file', 'database', 'sharedpref', 'external', 'device_root',
               'device_file', 'device_database', 'device_sharedpref'}
    for branch in root:
        require(len(branch) == len(domains) and all(c.tag == 'exclude' and c.get('path') == '.' for c in branch)
                and {c.get('domain') for c in branch} == domains, 'exclude all data domains')


def binary_manifest(data):
    """Decode the packaged Android XML subset; fail closed on unsupported structure."""
    kind, header, size = struct.unpack_from('<HHI', data)
    require(kind == 3 and header == 8 and size == len(data), 'binary XML envelope')
    strings, stack, root = [], [], None
    offset = header
    while offset < size:
        kind, head, length = struct.unpack_from('<HHI', data, offset)
        require(length >= head >= 8 and offset + length <= size, 'XML chunk bounds')
        if kind == 1:
            count, styles, flags, start, _ = struct.unpack_from('<IIIII', data, offset + 8)
            require(count < 4096 and styles == 0, 'bounded XML strings')
            def read_length(pos, utf8):
                unit = 1 if utf8 else 2
                value = int.from_bytes(data[pos:pos + unit], 'little'); pos += unit
                mask = 0x80 if utf8 else 0x8000
                if value & mask:
                    value = ((value & (mask - 1)) << (8 * unit)) | int.from_bytes(data[pos:pos + unit], 'little')
                    pos += unit
                return value, pos
            for index in range(count):
                position = offset + start + struct.unpack_from('<I', data, offset + head + 4 * index)[0]
                utf8 = bool(flags & 0x100)
                length_chars, position = read_length(position, utf8)
                if utf8:
                    count_bytes, position = read_length(position, True)
                else:
                    count_bytes = length_chars * 2
                require(position + count_bytes <= offset + length, 'string bounds')
                strings.append(data[position:position + count_bytes].decode('utf-8' if utf8 else 'utf-16le'))
        elif kind == 0x102:
            ns, name, attr_start, attr_size, count = struct.unpack_from('<IIHHH', data, offset + 16)
            require(attr_size == 20 and count < 128, 'attribute bounds')
            element = ET.Element(strings[name])
            for i in range(count):
                pos = offset + 16 + attr_start + i * attr_size
                require(pos + 20 <= offset + length, 'attribute extent')
                ans, aname, raw, _, _, value_type, value = struct.unpack_from('<IIIHBBI', data, pos)
                key = ('' if ans == 0xffffffff else '{' + strings[ans] + '}') + strings[aname]
                if raw != 0xffffffff:
                    text = strings[raw]
                elif value_type == 3:
                    text = strings[value]
                elif value_type == 0x12:
                    text = 'true' if value else 'false'
                elif value_type in (0x10, 0x11):
                    text = str(value)
                elif value_type == 1:
                    text = '@' + str(value)
                else:
                    raise AssertionError('unsupported attribute value')
                require(key not in element.attrib, 'duplicate attribute')
                element.set(key, text)
            if stack:
                stack[-1].append(element)
            else:
                require(root is None, 'one XML root'); root = element
            stack.append(element)
        elif kind == 0x103:
            require(stack and stack[-1].tag == strings[struct.unpack_from('<I', data, offset + 20)[0]], 'balanced XML')
            stack.pop()
        else:
            require(kind in (0x100, 0x101, 0x180), 'unsupported XML chunk')
        offset += length
    require(root is not None and not stack, 'complete XML')
    return root


def unsigned_metadata_policy(data, archive):
    # Dependency information is an APK signing-block pair, not a ZIP member.
    # No signing block is allowed in this explicitly unsigned development output.
    require(data[archive.start_dir - 16:archive.start_dir] != b'APK Sig Block 42',
            'no APK signing block')
    require(not any(n.startswith('BUNDLE-METADATA/com.android.tools.build.libraries/')
                    or n.rsplit('/', 1)[-1] in ('sdkDependencyData.pb', 'dependencies.pb')
                    for n in archive.namelist()), 'no packaged dependency metadata')


def metadata_outputs_policy(build):
    # Stale outputs are a failure too: use a fresh build directory, never delete
    # evidence to make this check pass. The ordinary dependency report may exist;
    # it is NOT the encrypted SDK payload or evidence of signing-block insertion.
    for relative in ('intermediates/sdk_dependency_data', 'outputs/sdk-dependencies'):
        require(not os.path.lexists(build / relative), 'no generated SDK dependency payload/report')


def metadata_package_tests():
    def check(data):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            unsigned_metadata_policy(data, archive)

    def fixture(name):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w') as archive:
            archive.writestr(name, b'fixture')
        return stream.getvalue()

    plain = fixture('classes.dex')
    check(plain)
    # Synthetic block marker placed before the central directory, with its ZIP
    # offset updated. No real APK is modified; no signature validity is claimed.
    with zipfile.ZipFile(io.BytesIO(plain)) as archive:
        start = archive.start_dir
    blocked = bytearray(plain[:start] + b'APK Sig Block 42' + plain[start:])
    struct.pack_into('<I', blocked, len(blocked) - 6, start + 16)
    cases = [(blocked, 'no APK signing block')]
    cases += [(fixture(name), 'no packaged dependency metadata') for name in (
        'sdkDependencyData.pb', 'dependencies.pb',
        'BUNDLE-METADATA/com.android.tools.build.libraries/other.pb')]
    for data, reason in cases:
        try:
            check(data)
        except AssertionError as failure:
            require(str(failure) == reason, 'specific unsigned metadata rejection')
        else:
            raise AssertionError('unsigned metadata negative accepted')
    with tempfile.TemporaryDirectory(prefix='pdva-metadata-fixture-') as temp:
        root = Path(temp)
        metadata_outputs_policy(root)
        report = root / 'intermediates/metadata_library_dependencies_report/release/dependencies.pb'
        report.parent.mkdir(parents=True)
        report.write_bytes(b'ordinary-report-fixture')
        metadata_outputs_policy(root)
        for index, relative in enumerate(('intermediates/sdk_dependency_data', 'outputs/sdk-dependencies')):
            build = root / str(index)
            (build / relative).mkdir(parents=True)
            try:
                metadata_outputs_policy(build)
            except AssertionError as failure:
                require(str(failure) == 'no generated SDK dependency payload/report',
                        'specific intermediate rejection')
            else:
                raise AssertionError('SDK output negative accepted')
    print('PASS: unsigned metadata fixtures; 6 specific negatives; ordinary report allowed (not APK evidence)')


def package_policy(apk):
    data = apk.read_bytes()
    with zipfile.ZipFile(apk) as archive:
        names = archive.namelist()
        require(len(names) == len(set(names)), 'unique ZIP entries')
        require(not any(n.startswith(('lib/', 'assets/')) or n.lower().endswith(('.so', '.rsa', '.dsa', '.ec', '.sf'))
                        for n in names), 'no native payloads/assets/v1 signatures')
        unsigned_metadata_policy(data, archive)
        manifest_policy(binary_manifest(archive.read('AndroidManifest.xml')), packaged=True)
        # AAPT2 shortens resource ZIP paths in release packages. Inspect the sole
        # compiled XML resource without rewriting or normalizing any APK bytes.
        resources = [n for n in names if n.startswith('res/') and n.endswith('.xml')]
        require(len(resources) == 1, 'one compiled extraction-rules resource')
        extraction_policy(binary_manifest(archive.read(resources[0])))
        dex = [archive.read(n) for n in names if re.fullmatch(r'classes\d*\.dex', n)]
        require(dex, 'packaged DEX exists')
        for content in dex:
            for forbidden in (b'Ljava/net/', b'Landroid/net/', b'Ljava/lang/ProcessBuilder;',
                              b'Ljava/lang/Runtime;', b'Ljava/lang/reflect/', b'Ldalvik/system/DexClassLoader;'):
                require(forbidden not in content, 'prohibited DEX reference')
    require(tuple(apk.parts[-4:]) == ('outputs', 'apk', 'release',
                                    'memory-diagnostic-release-unsigned.apk'), 'diagnostic output location')
    metadata_outputs_policy(apk.parents[3])
    require(apk.read_bytes() == data, 'package unchanged during inspection')
    print('PASS: unsigned package manifest/DEX/native/signature inventory; no SDK dependency outputs '
          '(not signed-stage proof or qualification)')


def jvm_tests(java_home, android_jar):
    suffix = '.exe' if os.name == 'nt' else ''
    def tool(name):
        return str(java_home / 'bin' / (name + suffix))
    sources = [JAVA / 'Experiment.java', JAVA / 'Attempt.java',
               MODULE / 'src/test/java/org/pdva/memorydiagnostic/ExperimentTest.java']
    with tempfile.TemporaryDirectory(prefix='pdva-memory-') as temp:
        work = Path(temp)
        def compile_java(arguments):
            result = subprocess.run([tool('javac'), *arguments], capture_output=True, text=True, check=True, timeout=60)
            require(not result.stderr and not result.stdout, 'clean compiler completion')
        compile_java(['-d', str(work), *map(str, sources)])
        result = subprocess.run([tool('java'), '-cp', str(work), 'org.pdva.memorydiagnostic.ExperimentTest'],
                                capture_output=True, text=True, check=True, timeout=30)
        require(result.stdout.startswith('PASS: ') and not result.stderr, 'JVM complete receipt')
        print(result.stdout.strip())
        # Compile a real cleanup-removal mutant; reject at a behavioral assertion,
        # not because compilation, startup or a timeout happened to fail.
        mutant = work / 'Experiment.java'
        original = sources[0].read_text()
        require(original.count('ops.close();') == 1, 'mutation anchor')
        mutant.write_text(original.replace('ops.close();', ''), encoding='utf-8')
        compile_java(['-d', str(work), str(mutant), *map(str, sources[1:])])
        result = subprocess.run([tool('java'), '-cp', str(work), 'org.pdva.memorydiagnostic.ExperimentTest'],
                                capture_output=True, text=True, timeout=30)
        require(result.returncode == 1 and 'AssertionError: exact bounded sequence' in result.stderr,
                'cleanup-removal mutant must fail expected assertion')
        print('PASS: compiled cleanup-removal mutant rejected')
        activity_fixture(work, tool, compile_java)
        if android_jar:
            compile_java(['-classpath', str(android_jar), '-d', str(work / 'sdk-classes'),
                          *map(str, JAVA.glob('*.java'))])
            print('PASS: all application Java compiles against Android SDK (no runtime execution)')


def activity_fixture(work, tool, compile_java):
    # Execute the actual Activity bytecode against tiny deterministic desktop
    # framework doubles. These are intentionally NOT Android lifecycle evidence.
    fixtures = {
        'android/os/Bundle.java': 'package android.os; public class Bundle {}',
        'android/content/SharedPreferences.java': '''package android.content;
public class SharedPreferences {
 public static boolean started;
 public boolean getBoolean(String key, boolean fallback) { return started; }
 public SharedPreferences edit() { return this; }
 public SharedPreferences putBoolean(String key, boolean value) { return this; }
 public boolean commit() { started = true; return true; }
}''',
        'android/app/Activity.java': '''package android.app;
public class Activity {
 public static final int MODE_PRIVATE = 0;
 public void onCreate(android.os.Bundle state) {}
 public android.content.SharedPreferences getSharedPreferences(String name, int mode) {
  return new android.content.SharedPreferences();
 }
 public void setContentView(android.view.View view) {}
}''',
        'android/view/View.java': '''package android.view;
public class View {
 public interface OnClickListener { void onClick(View v); }
 public interface OnApplyWindowInsetsListener { WindowInsets onApplyWindowInsets(View v, WindowInsets i); }
 public void setPadding(int a, int b, int c, int d) {}
 public void setOnApplyWindowInsetsListener(OnApplyWindowInsetsListener listener) {}
}''',
        'android/graphics/Insets.java': '''package android.graphics;
public class Insets { public int left, top, right, bottom; }''',
        'android/view/WindowInsets.java': '''package android.view;
public class WindowInsets {
 public static class Type {
  public static int systemBars() { return 1; }
  public static int displayCutout() { return 2; }
 }
 public android.graphics.Insets getInsets(int type) { return new android.graphics.Insets(); }
}''',
        'android/widget/ScrollView.java': '''package android.widget;
public class ScrollView extends android.view.View {
 public ScrollView(android.app.Activity context) {}
 public void addView(LinearLayout layout) {}
}''',
        'android/widget/TextView.java': '''package android.widget;
public class TextView extends android.view.View {
 public String text;
 public TextView(android.app.Activity context) {}
 public void setText(String value) { text = value; }
}''',
        'android/widget/Button.java': '''package android.widget;
public class Button extends TextView {
 public static Button last;
 public boolean enabled;
 public android.view.View.OnClickListener listener;
 public Button(android.app.Activity context) { super(context); last = this; }
 public void setEnabled(boolean value) { enabled = value; }
 public void setOnClickListener(android.view.View.OnClickListener value) { listener = value; }
}''',
        'android/widget/LinearLayout.java': '''package android.widget;
public class LinearLayout extends android.view.View {
 public static final int VERTICAL = 1;
 public static java.util.List<TextView> children;
 public LinearLayout(android.app.Activity context) { children = new java.util.ArrayList<>(); }
 public void setOrientation(int value) {}
 public void setPadding(int a, int b, int c, int d) {}
 public void addView(TextView view) { children.add(view); }
}''',
        'org/pdva/memorydiagnostic/AndroidOps.java': '''package org.pdva.memorydiagnostic;
final class AndroidOps implements Experiment.Ops {
 static int creates;
 public int api() { return 37; }
 public boolean arm64() { return true; }
 public boolean bit64() { return true; }
 public long pageSize() { return 4096; }
 public void create() {
  if (!android.content.SharedPreferences.started) throw new AssertionError("marker precedes acquisition");
  creates++;
 }
 public void resize(long size) {}
 public void mapRW(long size) {}
 public void mapRX(long size) {}
 public void unmapRX(long size) {}
 public void unmapRW(long size) {}
 public void close() {}
}''',
        'org/pdva/memorydiagnostic/ActivityTest.java': '''package org.pdva.memorydiagnostic;
import android.widget.Button;
import android.widget.LinearLayout;
public class ActivityTest {
 static void check(boolean ok) { if (!ok) throw new AssertionError("Activity control"); }
 public static void main(String[] args) {
  new MainActivity().onCreate(null);
  check(AndroidOps.creates == 0 && Button.last.enabled);
  Button first = Button.last;
  first.listener.onClick(first);
  check(AndroidOps.creates == 1 && !first.enabled);
  check(LinearLayout.children.get(2).text.startsWith("Result=Admitted"));
  first.listener.onClick(first);
  check(AndroidOps.creates == 1);
  new MainActivity().onCreate(new android.os.Bundle());
  check(AndroidOps.creates == 1 && !Button.last.enabled);
  check(LinearLayout.children.get(2).text.startsWith("Result=Unknown"));
  new MainActivity().onCreate(null);
  check(!Button.last.enabled && AndroidOps.creates == 1);
  android.content.SharedPreferences.started = false;
  new MainActivity().onCreate(new android.os.Bundle());
  check(!Button.last.enabled && AndroidOps.creates == 1);
  System.out.println("PASS: actual Activity initiation/recreation bytecode with desktop framework doubles");
 }
}''',
    }
    paths = []
    for name, content in fixtures.items():
        path = work / 'activity-fixture' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')
        paths.append(str(path))
    classes = work / 'activity-classes'
    compile_java(['-d', str(classes), *paths, *map(str, [JAVA / 'Experiment.java', JAVA / 'Attempt.java', JAVA / 'MainActivity.java'])])
    result = subprocess.run([tool('java'), '-cp', str(classes), 'org.pdva.memorydiagnostic.ActivityTest'],
                            check=True, capture_output=True, text=True, timeout=30)
    require(result.stdout.startswith('PASS: actual Activity') and not result.stderr, 'Activity receipt')
    print(result.stdout.strip())


class QualificationRejection(ValueError):
    """Stable public reason only; never include private paths, bytes or receipts."""


QUALIFICATION_EXPIRES = 1796688000  # 2026-12-08 00:00 UTC; earlier stop conditions still apply


def qualification_require(condition, code):
    if not condition:
        raise QualificationRejection(code)


class SigningFields:
    """Re-reviewed historical PDVA framing; independent approval remains required."""
    def __init__(self, data):
        self.data, self.pos = data, 0

    def take(self, size):
        qualification_require(0 <= size <= len(self.data) - self.pos, 'signing-field-bounds')
        value = self.data[self.pos:self.pos + size]
        self.pos += size
        return value

    def number(self, size=4):
        return int.from_bytes(self.take(size), 'little')

    def field(self):
        return self.take(self.number())

    def end(self):
        qualification_require(self.pos == len(self.data), 'signing-trailing-field')


def signed_v2(value):
    outer = SigningFields(value)
    sequence = SigningFields(outer.field()); outer.end()
    signer = SigningFields(sequence.field()); sequence.end()  # exactly one signer
    signed = SigningFields(signer.field())
    signatures, key = signer.field(), signer.field(); signer.end()
    digests, certificates, attributes = signed.field(), signed.field(), signed.field()
    # No undocumented extensions, rotation, attributes or extra certificates.
    signed.end()
    qualification_require(key and not attributes, 'unsupported-v2-attributes-or-key')
    certs = SigningFields(certificates)
    certificate = certs.field(); certs.end()
    qualification_require(certificate, 'missing-v2-certificate')

    def algorithms(raw, digest=False):
        fields, seen = SigningFields(raw), []
        while fields.pos < len(raw):
            record = SigningFields(fields.field())
            algorithm, payload = record.number(), record.field(); record.end()
            qualification_require(algorithm not in seen, 'duplicate-signature-algorithm')
            qualification_require(algorithm in (0x0103, 0x0201) and payload
                                  and (not digest or len(payload) == 32), 'unsupported-signature-algorithm')
            seen.append(algorithm)
        qualification_require(seen, 'missing-signature-algorithm')
        return seen

    qualification_require(algorithms(digests, True) == algorithms(signatures), 'signature-algorithm-mismatch')
    return hashlib.sha256(certificate).hexdigest()  # identity only, NOT verification


def signed_block(raw):
    qualification_require(32 <= len(raw) <= 4 * 1024 * 1024
                          and raw[-16:] == b'APK Sig Block 42', 'signing-envelope')
    qualification_require(int.from_bytes(raw[:8], 'little') ==
                          int.from_bytes(raw[-24:-16], 'little') == len(raw) - 8, 'signing-size')
    fields, seen, certificate = SigningFields(raw[8:-24]), set(), None
    while fields.pos < len(fields.data):
        pair = SigningFields(fields.take(fields.number(8)))
        identifier = pair.number()
        qualification_require(identifier not in seen, 'duplicate-signing-pair')
        seen.add(identifier)
        qualification_require(identifier != 0x504b4453, 'dependency-metadata-pair')
        qualification_require(identifier in (0x7109871a, 0x42726577), 'unsupported-signing-pair')
        value = pair.take(len(pair.data) - pair.pos)
        if identifier == 0x7109871a:
            certificate = signed_v2(value)
        else:
            qualification_require(not any(value), 'nonzero-signing-padding')
    qualification_require(certificate is not None, 'missing-v2-pair')
    return certificate


def signed_zip(raw):
    """Conservative non-ZIP64 profile; original bytes are never rewritten."""
    qualification_require(22 <= len(raw) <= 32 * 1024 * 1024, 'apk-size')
    # No ZIP comment, trailing data, multi-disk, ZIP64, prefixes or hidden records.
    end = len(raw) - 22
    qualification_require(raw[end:end + 4] == b'PK\x05\x06', 'zip-eocd')
    disk, cd_disk, count_disk, count, size, central, comment = struct.unpack_from('<4H2IH', raw, end + 4)
    qualification_require(disk == cd_disk == comment == 0 and 0 < count == count_disk <= 128
                          and central + size == end and central >= 32, 'zip-layout')
    block_size = int.from_bytes(raw[central - 24:central - 16], 'little')
    qualification_require(24 <= block_size <= min(4 * 1024 * 1024 - 8, central - 8), 'signing-block-bounds')
    start = central - block_size - 8
    certificate = signed_block(raw[start:central])
    local, cursor, payloads = 0, central, {}

    def extras(data):
        fields, seen = SigningFields(data), set()
        while fields.pos < len(data):
            identifier, length = fields.number(2), fields.number(2)
            value = fields.take(length)
            qualification_require(identifier not in seen, 'duplicate-zip-extra')
            seen.add(identifier)
            qualification_require(identifier == 0xd935 and len(value) >= 2
                                  and int.from_bytes(value[:2], 'little') in (4, 4096, 16384)
                                  and not any(value[2:]), 'unsupported-zip-extra')

    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            qualification_require(len(entries) == count and archive.start_dir == central, 'zip-inventory')
            total = 0
            for entry in entries:
                qualification_require(cursor + 46 <= end and raw[cursor:cursor + 4] == b'PK\x01\x02', 'central-header')
                name_len, extra_len, comment_len = struct.unpack_from('<3H', raw, cursor + 28)
                next_cursor = cursor + 46 + name_len + extra_len + comment_len
                qualification_require(next_cursor <= end and not comment_len, 'central-extent')
                name = raw[cursor + 46:cursor + 46 + name_len]
                qualification_require(re.fullmatch(rb'[A-Za-z0-9_./-]+', name) is not None
                                      and all(p not in ('', '.', '..') for p in entry.filename.split('/'))
                                      and entry.filename.encode('ascii') == name, 'zip-name')
                qualification_require(entry.filename not in payloads, 'duplicate-zip-name')
                qualification_require(entry.flag_bits in (0, 0x800) and entry.compress_type in (0, 8)
                                      and entry.extract_version <= 20 and entry.volume == 0
                                      and entry.file_size <= 8 * 1024 * 1024
                                      and entry.header_offset == local
                                      and (entry.external_attr >> 16) & 0o170000 in (0, stat.S_IFREG),
                                      'unsupported-zip-entry')
                total += entry.file_size
                qualification_require(total <= 16 * 1024 * 1024, 'zip-expanded-size')
                qualification_require(local + 30 <= start and raw[local:local + 4] == b'PK\x03\x04', 'local-header')
                version, flags, method, stamp, date, crc, compressed, expanded, nl, el = struct.unpack_from(
                    '<5H3I2H', raw, local + 4)
                header_end = local + 30 + nl + el
                qualification_require(header_end + compressed <= start and
                                      (version, flags, method, crc, compressed, expanded, nl) ==
                                      (entry.extract_version, entry.flag_bits, entry.compress_type,
                                       entry.CRC, entry.compress_size, entry.file_size, name_len)
                                      and raw[local + 10:local + 14] == raw[cursor + 12:cursor + 16]
                                      and raw[local + 30:local + 30 + nl] == name, 'local-central-mismatch')
                extras(raw[local + 30 + nl:header_end]); extras(entry.extra)
                compressed_bytes = raw[header_end:header_end + compressed]
                if method == 0:
                    qualification_require(compressed == expanded, 'stored-zip-size')
                else:
                    decoder = zlib.decompressobj(-15)
                    decoded = decoder.decompress(compressed_bytes, expanded + 1)
                    qualification_require(decoder.eof and not decoder.unused_data and not decoder.unconsumed_tail
                                          and len(decoded) == expanded, 'deflate-extent')
                payloads[entry.filename] = archive.read(entry)  # includes CRC verification
                local, cursor = header_end + compressed, next_cursor
            qualification_require(local == start and cursor == end, 'zip-hidden-records')
    except (zipfile.BadZipFile, NotImplementedError, UnicodeError, RuntimeError, zlib.error):
        raise QualificationRejection('zip-decode') from None
    return payloads, certificate


def signed_package(payloads):
    names = set(payloads)
    required = {'AndroidManifest.xml', 'classes.dex', 'resources.arsc'}
    optional = {'META-INF/com/android/build/gradle/app-metadata.properties', 'META-INF/version-control-info.textproto'}
    xmls = {n for n in names if re.fullmatch(r'res/[A-Za-z0-9_-]+\.xml', n)}
    qualification_require(required <= names and len(xmls) == 1 and names <= required | optional | xmls,
                          'signed-package-inventory')
    try:
        manifest = binary_manifest(payloads['AndroidManifest.xml'])
        qualification_require(len(manifest.findall('uses-sdk')) == 1, 'signed-package-sdk-count')
        manifest_policy(manifest, packaged=True)
        extraction_policy(binary_manifest(payloads[next(iter(xmls))]))
    except (AssertionError, IndexError, struct.error, UnicodeError):
        raise QualificationRejection('signed-package-policy') from None
    qualification_require(payloads['classes.dex'].startswith(b'dex\n'), 'signed-package-dex')
    # This is a policy screen; authenticated source/build correspondence remains
    # mandatory for DEX semantics and the unchanged one-attempt boundary.
    for forbidden in (b'Ljava/net/', b'Landroid/net/', b'Ljava/lang/ProcessBuilder;',
                      b'Ljava/lang/Runtime;', b'Ljava/lang/reflect/', b'Ldalvik/system/DexClassLoader;'):
        qualification_require(forbidden not in payloads['classes.dex'], 'signed-package-capability')


def original_snapshot(path):
    path = Path(path)
    qualification_require(not any(p.is_symlink() or getattr(p.lstat(), 'st_file_attributes', 0) & 0x400
                                  for p in (path, *path.parents)), 'artifact-alias')
    qualification_require(stat.S_ISREG(path.lstat().st_mode), 'artifact-type-size')
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0)
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        before = os.fstat(stream.fileno())
        qualification_require(stat.S_ISREG(before.st_mode) and 0 < before.st_size <= 32 * 1024 * 1024,
                              'artifact-type-size')
        raw = stream.read(32 * 1024 * 1024 + 1)
        after = os.fstat(stream.fileno())
    # CPython 3.12 Windows stat/fstat expose different ctime semantics. Compare
    # ctime only within the open handle; retain portable file ID/mtime plus bytes.
    identity = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)
    qualification_require(identity(before) == identity(after) == identity(path.stat())
                          and before.st_ctime_ns == after.st_ctime_ns
                          and len(raw) == before.st_size, 'artifact-changed')
    return identity(before), raw


def exact_original_bytes(left, right):
    qualification_require(left == right, 'original-bytes-differ')


def original_pair(paths):
    qualification_require(len(paths) == 2, 'original-pair-count')
    snapshots = [original_snapshot(p) for p in paths]
    qualification_require(snapshots[0][0][:2] != snapshots[1][0][:2], 'same-original-file')
    exact_original_bytes(snapshots[0][1], snapshots[1][1])
    return snapshots


def unchanged_originals(paths, snapshots):
    qualification_require([original_snapshot(p) for p in paths] == snapshots, 'artifact-replaced')


def receipt_consistency(receipts, raw, source, now):
    """Reject contradictions; well-formed claims are NOT authenticated evidence."""
    qualification_require(type(receipts) is list and len(receipts) == 2, 'missing-build-receipts')
    fields = {'build', 'checkout', 'outputs', 'dependency_home', 'retained', 'execution', 'operator',
              'source', 'apk', 'inputs', 'tools', 'signer', 'started', 'finished', 'expires', 'fresh', 'copied'}
    for row in receipts:
        qualification_require(type(row) is dict and set(row) == fields, 'build-receipt-schema')
        qualification_require(all(type(row[k]) is str and re.fullmatch('[0-9a-f]{64}', row[k])
                                  for k in fields - {'started', 'finished', 'expires', 'fresh', 'copied'}),
                              'build-receipt-identity')
        qualification_require(all(type(row[k]) is int for k in ('started', 'finished', 'expires'))
                              and 0 < row['started'] < row['finished'] <= now < row['expires']
                              <= QUALIFICATION_EXPIRES, 'build-receipt-time')
        qualification_require(row['fresh'] is True and row['copied'] is False, 'build-receipt-freshness')
        qualification_require(row['source'] == source and row['apk'] == hashlib.sha256(raw).hexdigest(),
                              'build-receipt-correspondence')
    for key in ('build', 'checkout', 'outputs', 'dependency_home', 'retained', 'execution', 'operator'):
        qualification_require(receipts[0][key] != receipts[1][key], 'build-receipt-independence')
    for key in ('source', 'inputs', 'tools', 'signer'):
        qualification_require(receipts[0][key] == receipts[1][key], 'build-receipt-inputs')


def qualified_authority(receipts):
    """No independent authority/receipt authentication is available in this repo.

    Deliberately no CLI trust hash, environment bypass, boolean approval, fake
    runner or caller-supplied success callback. A separately reviewed integration
    must authenticate the custody, administration, tool and fresh-build packet
    before this boundary can return an authorized signer and SDK tool command.
    Never replace this with acceptance of receipt_consistency alone.
    """
    raise QualificationRejection('independent-qualification-authority-unavailable')


def read_build_receipts(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            qualification_require(key not in result, 'duplicate-receipt-field')
            result[key] = value
        return result
    with Path(path).open('rb') as stream:
        data = stream.read(65537)
    qualification_require(len(data) <= 65536, 'receipt-size')
    try:
        return json.loads(data, object_pairs_hook=unique)
    except (UnicodeError, json.JSONDecodeError):
        raise QualificationRejection('receipt-json') from None


def verified_signature_output(result, expected):
    """Parse SDK verification output; calling this on fixture text proves no signature."""
    qualification_require(result.returncode == 0 and not result.stderr and result.stdout.startswith('Verifies\n'),
                          'signature-verification-failed')
    text = result.stdout
    schemes = re.findall(r'^Verified using (v[0-9.]+) scheme .*: (true|false)$', text, re.M)
    qualification_require(len(schemes) == 5 and dict(schemes) ==
                          {'v1': 'false', 'v2': 'true', 'v3': 'false', 'v3.1': 'false', 'v4': 'false'},
                          'unsupported-verified-schemes')
    certs = re.findall(r'^Signer #1 certificate SHA-256 digest: ([0-9a-f]{64})$', text, re.M)
    qualification_require(certs == [expected] and text.count('certificate SHA-256 digest:') == 1
                          and re.findall(r'^Number of signers: (.+)$', text, re.M) == ['1'], 'unauthorized-signer')
    qualification_require('WARNING' not in text and 'DOES NOT VERIFY' not in text, 'signature-warning')


def qualification_source_identity(snapshot):
    return hashlib.sha256(b''.join(
        len(part).to_bytes(8, 'big') + part
        for path, (mode, blob) in sorted(snapshot.items()) for part in (path.encode(), mode.encode(), blob)
    )).hexdigest()


def qualify_signed_pair(paths, receipts=None):
    """Read-only staged verifier. There is currently NO successful admission path."""
    snapshot = working_source()
    verify_qualification(snapshot, (SOURCE_BASE, PROTECTED.copy()))
    originals = original_pair(paths)
    certificates = []
    for _, raw in originals:
        payloads, certificate = signed_zip(raw)
        signed_package(payloads)
        certificates.append(certificate)
    source = qualification_source_identity(snapshot)
    receipt_consistency(receipts, originals[0][1], source, int(time.time()))
    authority = qualified_authority(receipts)  # STOP until independent authentication exists
    # Integration contract for a future reviewed authority, not an active trust
    # configuration. command must be an authenticated absolute SDK/JDK invocation
    # with a qualified, sanitized process environment (no ambient JVM injections).
    for path, certificate in zip(paths, certificates):
        qualification_require(certificate == authority['signer'], 'unauthorized-signer')
        result = subprocess.run([*authority['command'], 'verify', '--verbose', '--print-certs',
                                 '--min-sdk-version', '37', '--max-sdk-version', '37', '-Werr', str(Path(path).resolve())],
                                capture_output=True, text=True, timeout=60, env=authority['environment'], check=False)
        verified_signature_output(result, authority['signer'])
    unchanged_originals(paths, originals)
    qualification_require(working_source() == snapshot, 'qualification-source-changed')
    # Even a future adapter must explicitly add and review final admission;
    # removing the unavailable-authority detector alone cannot qualify artifacts.
    raise QualificationRejection('final-admission-not-implemented')


def signed_qualification_tests():
    """Disposable synthetic bytes ONLY: no keys, signing, APK execution or admission."""
    import copy
    from types import SimpleNamespace
    cases = []
    require(time.gmtime(QUALIFICATION_EXPIRES)[:6] == (2026, 12, 8, 0, 0, 0), 'fixed qualification expiration')

    def negative(function, arguments, code):
        cases.append((function, arguments, code))

    def rejected(function, arguments, code):
        try:
            function(*arguments)
        except QualificationRejection as failure:
            require(str(failure) == code, 'wrong qualification rejection: ' + code)
        else:
            raise AssertionError('qualification negative accepted: ' + code)

    def field(raw):
        return struct.pack('<I', len(raw)) + raw

    def v2(algorithm=0x0103, attributes=b'', duplicate=False):
        digest = field(struct.pack('<I', algorithm) + field(bytes(32)))
        signature = field(struct.pack('<I', algorithm) + field(b'SYNTHETIC-NOT-A-SIGNATURE'))
        data = field(digest * (2 if duplicate else 1)) + field(field(b'SYNTHETIC-NOT-A-CERTIFICATE')) + field(attributes)
        return field(field(field(data) + field(signature) + field(b'SYNTHETIC-NOT-A-KEY')))

    def block(pairs=None):
        if pairs is None:
            pairs = [(0x7109871a, v2())]
        data = b''.join(struct.pack('<QI', len(value) + 4, identifier) + value for identifier, value in pairs)
        size = struct.pack('<Q', len(data) + 24)
        return size + data + size + b'APK Sig Block 42'

    def xml(root):
        # Minimal string-valued binary XML fixture. Never compiled or installable.
        strings = []
        def index(value):
            if value not in strings:
                strings.append(value)
            return strings.index(value)
        def chunk(kind, body):
            return struct.pack('<HHI', kind, 16, 16 + len(body)) + bytes(8) + body
        def node(element):
            attrs = []
            for key, value in element.attrib.items():
                ns = index(NS[1:-1]) if key.startswith(NS) else 0xffffffff
                key = key[len(NS):] if key.startswith(NS) else key
                attrs.append(struct.pack('<IIIHBBI', ns, index(key), index(value), 8, 0, 3, index(value)))
            name = index(element.tag)
            begin = chunk(0x102, struct.pack('<II6H', 0xffffffff, name, 20, 20, len(attrs), 0, 0, 0) + b''.join(attrs))
            return begin + b''.join(node(c) for c in element) + chunk(0x103, struct.pack('<II', 0xffffffff, name))
        nodes = node(root)
        pool, offsets = b'', []
        for string in strings:
            encoded = string.encode()
            require(len(encoded) < 128, 'bounded fixture string')
            offsets.append(len(pool)); pool += bytes([len(string), len(encoded)]) + encoded + b'\0'
        start = 28 + 4 * len(strings)
        pool = (struct.pack('<HHI5I', 1, 28, start + len(pool), len(strings), 0, 0x100, start, 0)
                + b''.join(struct.pack('<I', n) for n in offsets) + pool)
        return struct.pack('<HHI', 3, 8, 8 + len(pool) + len(nodes)) + pool + nodes

    manifest = ET.parse(MODULE / 'src/main/AndroidManifest.xml').getroot()
    manifest.set('package', 'org.pdva.memorydiagnostic')
    manifest.set(NS + 'versionCode', '1'); manifest.set(NS + 'versionName', '0.1-diagnostic')
    ET.SubElement(manifest, 'uses-sdk', {NS + 'minSdkVersion': '37', NS + 'targetSdkVersion': '37'})
    payloads = {'AndroidManifest.xml': xml(manifest), 'classes.dex': b'dex\nSYNTHETIC-NOT-DEX',
                'resources.arsc': b'SYNTHETIC-NOT-RESOURCES',
                'res/policy.xml': xml(ET.parse(MODULE / 'src/main/res/xml/data_extraction_rules.xml').getroot())}

    def apk(signing=None, timestamp=(2026, 1, 1, 0, 0, 0), compression=0, extra=b''):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w') as archive:
            for name, data in payloads.items():
                entry = zipfile.ZipInfo(name, timestamp); entry.compress_type = compression
                entry.extra = extra
                archive.writestr(entry, data)
        raw = stream.getvalue(); central = struct.unpack_from('<I', raw, len(raw) - 6)[0]
        signing = block() if signing is None else signing
        result = bytearray(raw[:central] + signing + raw[central:])
        struct.pack_into('<I', result, len(result) - 6, central + len(signing))
        return bytes(result)

    raw = apk()
    parsed, certificate = signed_zip(raw)
    require(parsed == payloads and certificate == signed_block(block()), 'synthetic structural positive')
    require(signed_zip(apk(compression=8))[0] == payloads, 'synthetic deflate positive')
    signed_package(parsed); exact_original_bytes(raw, bytes(raw))
    for changed in (raw[:-1], raw + b'x', bytes([raw[0] ^ 1]) + raw[1:], apk(timestamp=(2026, 1, 2, 0, 0, 0))):
        negative(exact_original_bytes, (raw, changed), 'original-bytes-differ')
    for changed in (raw[:-1], raw + b'x'):
        negative(signed_zip, (changed,), 'zip-eocd')
    bad = bytearray(raw); struct.pack_into('<H', bad, len(bad) - 18, 1)
    negative(signed_zip, (bytes(bad),), 'zip-layout')
    bad = bytearray(raw); bad[10] ^= 1
    negative(signed_zip, (bytes(bad),), 'local-central-mismatch')
    bad = bytearray(raw); bad[30 + len('AndroidManifest.xml') + 4] ^= 1
    negative(signed_zip, (bytes(bad),), 'zip-decode')
    bad = bytearray(raw); central = struct.unpack_from('<I', bad, len(bad) - 6)[0]
    struct.pack_into('<I', bad, central + 42, 1)
    negative(signed_zip, (bytes(bad),), 'unsupported-zip-entry')
    negative(signed_zip, (apk(extra=struct.pack('<HHH', 0xd935, 2, 4) * 2),), 'duplicate-zip-extra')
    negative(signed_zip, (apk(extra=struct.pack('<HH', 0x9999, 0)),), 'unsupported-zip-extra')
    bad = bytearray(raw); struct.pack_into('<H', bad, central + 8, 1)
    negative(signed_zip, (bytes(bad),), 'unsupported-zip-entry')
    negative(signed_block, (block([(0x7109871a, v2()), (0x504b4453, b'metadata')]),), 'dependency-metadata-pair')
    negative(signed_block, (block([(0x7109871a, v2())] * 2),), 'duplicate-signing-pair')
    negative(signed_block, (block([(0xf05368c0, b'unsupported')]),), 'unsupported-signing-pair')
    negative(signed_block, (block([(0x42726577, b'x')]),), 'nonzero-signing-padding')
    negative(signed_block, (block([]),), 'missing-v2-pair')
    negative(signed_block, (bytes(8) + block()[8:],), 'signing-size')
    negative(signed_block, (block()[:-1],), 'signing-envelope')
    bad = bytearray(block()); struct.pack_into('<Q', bad, 8, 0xffffffffffffffff)
    negative(signed_block, (bytes(bad),), 'signing-field-bounds')
    negative(signed_v2, (v2() + b'x',), 'signing-trailing-field')
    negative(signed_v2, (v2(duplicate=True),), 'duplicate-signature-algorithm')
    negative(signed_v2, (v2(algorithm=0x9999),), 'unsupported-signature-algorithm')
    negative(signed_v2, (v2(attributes=field(struct.pack('<I', 1))),), 'unsupported-v2-attributes-or-key')
    for size in range(4):
        negative(signed_v2, (v2()[:size],), 'signing-field-bounds')
    for extra in ('lib/arm64-v8a/payload.so', 'assets/payload', 'sdkDependencyData.pb', 'META-INF/CERT.RSA'):
        negative(signed_package, ({**payloads, extra: b'synthetic'},), 'signed-package-inventory')
    for key, value in (('package', 'wrong.package'), (NS + 'versionCode', '2'), (NS + 'versionName', 'wrong')):
        tree = copy.deepcopy(manifest); tree.set(key, value)
        negative(signed_package, ({**payloads, 'AndroidManifest.xml': xml(tree)},), 'signed-package-policy')
    for target, key, value in (('application', 'debuggable', 'true'), ('uses-sdk', 'minSdkVersion', '36'),
                               ('uses-sdk', 'targetSdkVersion', '36')):
        tree = copy.deepcopy(manifest); tree.find(target).set(NS + key, value)
        negative(signed_package, ({**payloads, 'AndroidManifest.xml': xml(tree)},), 'signed-package-policy')
    tree = copy.deepcopy(manifest); ET.SubElement(tree, 'uses-permission', {NS + 'name': 'android.permission.INTERNET'})
    negative(signed_package, ({**payloads, 'AndroidManifest.xml': xml(tree)},), 'signed-package-policy')
    negative(signed_package, ({**payloads, 'classes.dex': b'dex\nLjava/net/Socket;'},), 'signed-package-capability')
    tree = copy.deepcopy(manifest); tree.append(copy.deepcopy(tree.find('uses-sdk')))
    negative(signed_package, ({**payloads, 'AndroidManifest.xml': xml(tree)},), 'signed-package-sdk-count')

    now = 1794355200  # fixed synthetic clock, not a current-time assertion
    row = {k: hashlib.sha256(k.encode()).hexdigest() for k in (
        'build', 'checkout', 'outputs', 'dependency_home', 'retained', 'execution', 'operator',
        'source', 'apk', 'inputs', 'tools', 'signer')}
    row.update(apk=hashlib.sha256(raw).hexdigest(), started=now - 20, finished=now - 10,
               expires=now + 60, fresh=True, copied=False)
    second = row.copy()
    for key in ('build', 'checkout', 'outputs', 'dependency_home', 'retained', 'execution', 'operator'):
        second[key] = hashlib.sha256(('second-' + key).encode()).hexdigest()
    receipts = [row, second]
    receipt_consistency(receipts, raw, row['source'], now)
    negative(receipt_consistency, (None, raw, row['source'], now), 'missing-build-receipts')
    for key, value, code in (
        ('expires', now, 'build-receipt-time'), ('started', now + 1, 'build-receipt-time'),
        ('expires', QUALIFICATION_EXPIRES + 1, 'build-receipt-time'),
        ('copied', True, 'build-receipt-freshness'), ('fresh', False, 'build-receipt-freshness'),
        ('apk', '0' * 64, 'build-receipt-correspondence'), ('source', '0' * 64, 'build-receipt-correspondence'),
        ('build', row['build'], 'build-receipt-independence'), ('retained', row['retained'], 'build-receipt-independence'),
        ('tools', '0' * 64, 'build-receipt-inputs'), ('signer', '0' * 64, 'build-receipt-inputs')):
        changed = copy.deepcopy(receipts); changed[1][key] = value
        negative(receipt_consistency, (changed, raw, row['source'], now), code)
    changed = copy.deepcopy(receipts); del changed[1]['execution']
    negative(receipt_consistency, (changed, raw, row['source'], now), 'build-receipt-schema')
    # Even complete, consistent synthetic claims cannot authenticate themselves.
    negative(qualified_authority, (receipts,), 'independent-qualification-authority-unavailable')
    output = 'Verifies\n' + ''.join(f'Verified using {v} scheme (fixture): {str(v == "v2").lower()}\n'
                                    for v in ('v1', 'v2', 'v3', 'v3.1', 'v4'))
    output += 'Number of signers: 1\nSigner #1 certificate SHA-256 digest: ' + certificate + '\n'
    result = SimpleNamespace(returncode=0, stdout=output, stderr='')
    verified_signature_output(result, certificate)  # parser test ONLY
    negative(verified_signature_output, (SimpleNamespace(returncode=1, stdout='DOES NOT VERIFY\n', stderr=''), certificate),
             'signature-verification-failed')
    negative(verified_signature_output, (result, '0' * 64), 'unauthorized-signer')
    negative(verified_signature_output, (SimpleNamespace(returncode=0, stdout=output.replace('v2 scheme (fixture): true',
             'v2 scheme (fixture): false'), stderr=''), certificate), 'unsupported-verified-schemes')
    negative(verified_signature_output, (SimpleNamespace(returncode=0, stdout=output +
             'Signer #2 certificate SHA-256 digest: ' + certificate + '\n', stderr=''), certificate), 'unauthorized-signer')

    with tempfile.TemporaryDirectory(prefix='pdva-synthetic-signed-structure-') as temp:
        paths = [Path(temp) / name for name in ('synthetic-a.bin', 'synthetic-b.bin')]
        for path in paths:
            path.write_bytes(raw)
        originals = original_pair(paths)
        unchanged_originals(paths, originals)
        rejected(original_pair, ([paths[0], paths[0]],), 'same-original-file')
        paths[1].write_bytes(raw + b'replacement')
        rejected(unchanged_originals, (paths, originals), 'artifact-replaced')
        paths[1].write_bytes(raw)
        replacement = Path(temp) / 'synthetic-replacement.bin'
        replacement.write_bytes(raw)
        originals = original_pair(paths)
        replacement.replace(paths[1])
        rejected(unchanged_originals, (paths, originals), 'artifact-replaced')
        receipt_file = Path(temp) / 'synthetic-receipts.json'
        receipt_file.write_text('{"build":1,"build":2}')
        rejected(read_build_receipts, (receipt_file,), 'duplicate-receipt-field')
        # Actual complete verifier never qualifies these structurally positive
        # fixtures: absence of receipts is a named, observed rejection.
        rejected(qualify_signed_pair, (paths,), 'missing-build-receipts')
        cli = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--signed-pair',
                              *map(str, paths)], capture_output=True, text=True, timeout=30)
        require(cli.returncode == 1 and not cli.stderr and cli.stdout.strip() ==
                'NOT QUALIFIED: missing-build-receipts; admission NOT RUN / Unknown', 'real signed-pair CLI denial')
        consistent = copy.deepcopy(receipts)
        current = int(time.time())
        for item in consistent:
            item.update(source=qualification_source_identity(working_source()), started=current - 20,
                        finished=current - 10, expires=min(current + 60, QUALIFICATION_EXPIRES))
        # The fixed policy expires: after that, time rejection replaces authority
        # rejection. Tests must never extend the actual policy to stay green.
        expected = ('independent-qualification-authority-unavailable'
                    if current < QUALIFICATION_EXPIRES else 'build-receipt-time')
        rejected(qualify_signed_pair, (paths, consistent), expected)
        receipt_file.write_text(json.dumps(consistent))
        cli = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--signed-pair', *map(str, paths),
                              '--build-receipts', str(receipt_file)], capture_output=True, text=True, timeout=30)
        require(cli.returncode == 1 and not cli.stderr and cli.stdout.strip() ==
                'NOT QUALIFIED: ' + expected + '; admission NOT RUN / Unknown', 'real untrusted-receipts CLI denial')

    mutants = {}
    for function, arguments, code in cases:
        rejected(function, arguments, code)
        if function.__name__ not in mutants:
            tree = ast.parse(inspect.getsource(function))
            tree.body[0].body = [ast.Pass()]
            namespace = globals().copy()
            exec(compile(ast.fix_missing_locations(tree), '<qualification-detector-removal>', 'exec'), namespace)
            mutants[function.__name__] = namespace[function.__name__]
        mutant = mutants[function.__name__]
        mutant(*arguments)  # must complete: arbitrary exceptions are not a kill
        try:
            rejected(mutant, arguments, code)
        except AssertionError as failure:
            require(type(failure) is AssertionError and str(failure) == 'qualification negative accepted: ' + code,
                    'wrong qualification mutant outcome')
        else:
            raise AssertionError('qualification mutant survived')
    print(f'PASS: synthetic signed-structure/byte/package/receipt/output controls; {len(cases)} specific negatives; '
          f'{len(cases)} detector-removal assertion failures ({len(mutants)} bodies); 8 file/CLI/admission negatives')
    print('Signed-APK qualification: NOT RUN / Unknown; fixtures and parsed signature text are not verification')


def unsigned_execution_claims(records, paths, originals, source, now):
    """Contradiction detection only; local records cannot authenticate execution."""
    qualification_require(type(records) is list and len(records) == 2, 'unsigned-execution-records')
    locations = []
    for row, path, (identity, raw) in zip(records, paths, originals):
        qualification_require(type(row) is dict and {
            'source', 'sdk', 'android_home', 'gradle_home', 'started_ns', 'finished_ns',
            'exit', 'initial_build_absent', 'source_unchanged', 'sdk_unchanged',
            'source_identity', 'apk', 'apk_identity', 'apk_sha256', 'trust'
        } <= row.keys(), 'unsigned-execution-schema')
        qualification_require(row['exit'] == 0 and row['initial_build_absent'] is True
                              and row['source_unchanged'] is True and row['sdk_unchanged'] is True
                              and row['trust'] == 'UNTRUSTED', 'unsigned-execution-state')
        qualification_require(type(row['started_ns']) is int and type(row['finished_ns']) is int
                              and 0 < row['started_ns'] < identity[3] <= row['finished_ns'] <= now,
                              'unsigned-execution-time')
        qualification_require(row['source_identity'] == source
                              and row['apk_sha256'] == hashlib.sha256(raw).hexdigest()
                              and row['apk_identity'] == list(identity)
                              and Path(row['apk']).resolve() == Path(path).resolve(),
                              'unsigned-execution-correspondence')
        roots = [Path(row[k]).resolve() for k in ('source', 'sdk', 'android_home', 'gradle_home')]
        qualification_require(Path(path).resolve() == roots[0] / 'android/memory-diagnostic/build/outputs/apk/release/memory-diagnostic-release-unsigned.apk',
                              'unsigned-output-location')
        locations.extend(roots)
    qualification_require(all(a != b and a not in b.parents and b not in a.parents
                              for i, a in enumerate(locations) for b in locations[i + 1:]),
                          'unsigned-execution-separation')


def unsigned_task_execution(log):
    tasks = re.findall(r'^> Task (:memory-diagnostic:\S+)([^\r\n]*)$', log, re.M)
    executed = {name for name, state in tasks if not state.strip()}
    empty = {':memory-diagnostic:' + name for name in ('preBuild', 'preReleaseBuild', 'generateReleaseAssets')}
    qualification_require('BUILD SUCCESSFUL' in log and 'BUILD FAILED' not in log
                          and 'FROM-CACHE' not in log
                          and all(state.strip() != 'UP-TO-DATE' or name in empty for name, state in tasks)
                          and {':memory-diagnostic:' + name for name in (
                              'compileReleaseJavaWithJavac', 'dexBuilderRelease', 'packageRelease',
                              'assembleRelease', 'diagnosticTest', 'lintRelease')} <= executed,
                          'unsigned-task-execution')


def unsigned_source_correspondence(source, snapshot):
    qualification_require(all((source / name).is_file() and not (source / name).is_symlink()
                              and (source / name).read_bytes() == blob
                              for name, (_, blob) in snapshot.items()), 'unsigned-source-correspondence')


def compare_unsigned_pair(paths, source_ref, records):
    """Bounded development observation, never signed or independent qualification."""
    snapshot = committed_source(source_ref)
    verify_current_source(snapshot, (SOURCE_BASE, PROTECTED.copy()))
    originals = original_pair(paths)  # ALL original bytes, before any ZIP interpretation.
    print('PASS: complete original unsigned bytes equal; package/execution checks still pending')
    unsigned_execution_claims(records, paths, originals, qualification_source_identity(snapshot), time.time_ns())
    for row, path, (_, raw) in zip(records, paths, originals):
        source = Path(row['source'])
        unsigned_source_correspondence(source, snapshot)
        log = (source.parent / 'execution.log').read_text(errors='strict')
        unsigned_task_execution(log)
        package_policy(Path(path))
        qualification_require(raw[-22:-18] == b'PK\x05\x06' and raw[-2:] == b'\0\0', 'unsigned-zip-end')
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            signed_package({entry.filename: archive.read(entry) for entry in archive.infolist()})
    unchanged_originals(paths, originals)
    print('PASS: complete original unsigned bytes equal; source/package/execution claims consistent; '
          'UNTRUSTED local observation, NOT independently authenticated or signed qualification')


def unsigned_pair_tests():
    """Synthetic contradiction controls; real builds are a separate experiment."""
    import copy
    raw = b'synthetic unsigned observation; not an APK'
    paths = [Path(tempfile.gettempdir()) / ('pdva-unsigned-fixture-' + x) / 'source/android/memory-diagnostic/build/outputs/apk/release/memory-diagnostic-release-unsigned.apk' for x in ('a', 'b')]
    originals = [((1, i + 1, len(raw), 20), raw) for i in range(2)]
    records = []
    for path, (identity, _) in zip(paths, originals):
        base = path.parents[7]
        records.append(dict(source=str(base / 'source'), sdk=str(base / 'sdk'),
                            android_home=str(base / 'android-home'), gradle_home=str(base / 'gradle-home'),
                            started_ns=10, finished_ns=30, exit=0, initial_build_absent=True,
                            source_unchanged=True, sdk_unchanged=True, source_identity='fixture',
                            apk=str(path), apk_identity=list(identity), apk_sha256=hashlib.sha256(raw).hexdigest(),
                            trust='UNTRUSTED'))
    unsigned_execution_claims(records, paths, originals, 'fixture', 40)
    cases = []
    for field, value, reason in (
        ('initial_build_absent', False, 'state'), ('exit', 1, 'state'),
        ('source_unchanged', False, 'state'), ('sdk_unchanged', False, 'state'),
        ('trust', 'APPROVED', 'state'), ('started_ns', 21, 'time'),
        ('finished_ns', 41, 'time'), ('source_identity', 'wrong', 'correspondence'),
        ('apk_sha256', 'wrong', 'correspondence'), ('apk_identity', [1, 99, len(raw), 20], 'correspondence'),
        ('apk', str(paths[0]), 'correspondence'),
        ('gradle_home', records[0]['gradle_home'], 'separation'),
        ('sdk', records[0]['sdk'], 'separation'),
        ('android_home', records[0]['android_home'], 'separation')):
        changed = copy.deepcopy(records); changed[1][field] = value
        cases.append((changed, 'unsigned-execution-' + reason))
    cases.extend([(None, 'unsigned-execution-records'), ([{}, {}], 'unsigned-execution-schema')])
    node = ast.parse(inspect.getsource(unsigned_execution_claims)).body[0]
    node.body = [ast.Pass()]
    namespace = globals().copy()
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), '<unsigned-detector-removal>', 'exec'), namespace)
    def reject(fn, rows, reason):
        try:
            fn(rows, paths, originals, 'fixture', 40)
        except QualificationRejection as failure:
            require(str(failure) == reason, 'specific unsigned rejection')
        else:
            raise AssertionError('unsigned negative accepted')
    for rows, reason in cases:
        reject(unsigned_execution_claims, rows, reason)
        namespace['unsigned_execution_claims'](rows, paths, originals, 'fixture', 40)
        try:
            reject(namespace['unsigned_execution_claims'], rows, reason)
        except AssertionError as failure:
            require(str(failure) == 'unsigned negative accepted', 'effective unsigned detector removal')
        else:
            raise AssertionError('unsigned detector removal survived')
    print('PASS: unsigned execution claims; 16 negatives / 16 effective detector-removal assertions (synthetic only)')
    log = ''.join('> Task :memory-diagnostic:' + name + '\n' for name in (
        'compileReleaseJavaWithJavac', 'dexBuilderRelease', 'packageRelease', 'assembleRelease',
        'diagnosticTest', 'lintRelease')) + 'BUILD SUCCESSFUL\n'
    unsigned_task_execution(log)
    unsigned_task_execution(log + '> Task :memory-diagnostic:preBuild UP-TO-DATE\n')
    bad_logs = [log.replace('packageRelease\n', 'packageRelease ' + state + '\n')
                for state in ('FROM-CACHE', 'UP-TO-DATE', 'SKIPPED', 'NO-SOURCE')]
    bad_logs += [log.replace('BUILD SUCCESSFUL', 'BUILD FAILED'),
                 log.replace('> Task :memory-diagnostic:compileReleaseJavaWithJavac\n', '')]
    node = ast.parse(inspect.getsource(unsigned_task_execution)).body[0]; node.body = [ast.Pass()]
    namespace = globals().copy()
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), '<task-detector-removal>', 'exec'), namespace)
    def reject_log(fn, text):
        try:
            fn(text)
        except QualificationRejection as failure:
            require(str(failure) == 'unsigned-task-execution', 'specific task rejection')
        else:
            raise AssertionError('task negative accepted')
    for text in bad_logs:
        reject_log(unsigned_task_execution, text)
        namespace['unsigned_task_execution'](text)
        try:
            reject_log(namespace['unsigned_task_execution'], text)
        except AssertionError as failure:
            require(str(failure) == 'task negative accepted', 'effective task detector removal')
        else:
            raise AssertionError('task detector removal survived')
    print('PASS: task execution claims; 6 negatives / 6 effective detector-removal assertions (synthetic only)')
    with tempfile.TemporaryDirectory(prefix='pdva-source-correspondence-') as temp:
        source = Path(temp)
        (source / 'fixture').write_bytes(b'fixture')
        unsigned_source_correspondence(source, {'fixture': ('100644', b'fixture')})
        node = ast.parse(inspect.getsource(unsigned_source_correspondence)).body[0]; node.body = [ast.Pass()]
        namespace = globals().copy()
        exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), '<export-detector-removal>', 'exec'), namespace)
        def reject_source(fn, snapshot):
            try:
                fn(source, snapshot)
            except QualificationRejection as failure:
                require(str(failure) == 'unsigned-source-correspondence', 'specific source correspondence rejection')
            else:
                raise AssertionError('source correspondence negative accepted')
        for snapshot in ({'missing': ('100644', b'fixture')}, {'fixture': ('100644', b'changed')}):
            reject_source(unsigned_source_correspondence, snapshot)
            namespace['unsigned_source_correspondence'](source, snapshot)
            try:
                reject_source(namespace['unsigned_source_correspondence'], snapshot)
            except AssertionError as failure:
                require(str(failure) == 'source correspondence negative accepted', 'effective correspondence removal')
            else:
                raise AssertionError('source correspondence removal survived')
    print('PASS: exported source correspondence; 2 negatives / 2 effective detector-removal assertions')


class SdkStateRejection(AssertionError):
    """Experimental SDK observation failure; never artifact admission."""


def sdk_require(condition, code):
    if not condition:
        raise SdkStateRejection(code)


def sdk_helpers():
    # Reuse the existing no-follow, descriptor-identity and ancestor controls.
    import importlib.util
    spec = importlib.util.spec_from_file_location('sdk_build_helpers', ROOT / 'android/build.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sdk_scan(root):
    """Complete point-in-time tree, including empty directories and root mode.

    Private output. Reject links/reparse points/special files instead of following
    or ignoring them. st_mode is the host's representation, not Windows ACLs.
    No cache-directory, hidden-file or extension exclusions.
    """
    root = Path(root)
    sdk_require(root.is_absolute() and '..' not in root.parts, 'sdk-root')
    helper = sdk_helpers()
    entries, aliases = {}, set()

    def identity(s):
        return (s.st_dev, s.st_ino, s.st_mode, s.st_nlink)

    def visit(path):
        name = path.relative_to(root).as_posix()
        sdk_require(name.casefold() not in aliases, 'sdk-alias')
        aliases.add(name.casefold())
        s = path.lstat()
        sdk_require(not stat.S_ISLNK(s.st_mode)
                    and not getattr(s, 'st_file_attributes', 0) & 0x400
                    and (stat.S_ISDIR(s.st_mode) or stat.S_ISREG(s.st_mode))
                    and (stat.S_ISDIR(s.st_mode) or s.st_nlink == 1), 'sdk-link-or-type')
        if stat.S_ISDIR(s.st_mode):
            helper.checked_stat(path, directory=True)
            children = sorted(path.iterdir())
            entries[name] = ('directory', *identity(s))
            for child in children:
                visit(child)
            end = path.lstat()
            sdk_require(identity(s) == identity(end) and s.st_mtime_ns == end.st_mtime_ns
                        and s.st_ctime_ns == end.st_ctime_ns
                        and children == sorted(path.iterdir()), 'sdk-scan-race')
        else:
            raw = helper.read_regular(path)
            end = path.lstat()
            sdk_require(identity(s) == identity(end) and s.st_mtime_ns == end.st_mtime_ns
                        and s.st_ctime_ns == end.st_ctime_ns, 'sdk-scan-race')
            entries[name] = ('file', *identity(end), len(raw),
                             hashlib.sha256(raw).hexdigest(), end.st_mtime_ns, end.st_ctime_ns)
    helper.check_parents(root)
    visit(root)
    return entries


SDK_PACKAGES = ('build-tools/36.0.0', 'platforms/android-37.0')
SDK_WRITER = 'com.android.repository.impl.manager.LocalRepoLoaderImpl.writeHashFile'
SDK_REPOSITORY_SHA256 = '9fd419f3307be633aaf7b02b52832521c1300d4bf9058cee83bb11139990a7f9'


def sdk_layout(entries):
    # This experiment has exactly two package.xml roots. Do not generalize the
    # upstream discovery exclusions or its MD5 into an input integrity check.
    sdk_require({p for p in entries if '/' not in p and p != '.'}
                == {'build-tools', 'platforms', 'licenses'}, 'sdk-layout')
    sdk_require({p for p in entries if p.endswith('/package.xml')}
                == {p + '/package.xml' for p in SDK_PACKAGES}
                and all(entries.get(p, (None,))[0] == 'directory' for p in SDK_PACKAGES),
                'sdk-layout')


def sdk_capture(root):
    """Call BEFORE the isolated operation; never reconstruct a past baseline."""
    entries = sdk_scan(root)
    sdk_require('.knownPackages' not in entries, 'sdk-preexisting-state')
    sdk_layout(entries)
    return {'schema': 1, 'trust': 'UNTRUSTED', 'root': str(Path(root)),
            'captured_ns': time.time_ns(), 'entries': entries}


def sdk_baseline(before, root):
    sdk_require(type(before) is dict and set(before) ==
                {'schema', 'trust', 'root', 'captured_ns', 'entries'}
                and type(before['schema']) is int and before['schema'] == 1
                and before['trust'] == 'UNTRUSTED' and before['root'] == str(Path(root))
                and type(before['captured_ns']) is int and 0 < before['captured_ns'] <= time.time_ns(),
                'sdk-baseline')
    entries = before['entries']
    sdk_require(type(entries) is dict and entries.get('.', (None,))[0] == 'directory', 'sdk-baseline')
    aliases = set()
    for name, row in entries.items():
        sdk_require(isinstance(name, str) and name and not name.startswith('/')
                    and '\\' not in name and ':' not in name
                    and (name == '.' or all(p not in ('', '.', '..') for p in name.split('/')))
                    and name.casefold() not in aliases, 'sdk-baseline')
        aliases.add(name.casefold())
        sdk_require(type(row) is tuple and len(row) in (5, 9)
                    and row[0] in ('file', 'directory')
                    and all(type(x) is int and x >= 0 for x in row[1:5])
                    and row[2] > 0, 'sdk-baseline')
        if row[0] == 'file':
            sdk_require(len(row) == 9 and stat.S_ISREG(row[3]) and row[4] == 1
                        and type(row[5]) is int and row[5] >= 0
                        and isinstance(row[6], str) and re.fullmatch('[0-9a-f]{64}', row[6])
                        and all(type(x) is int and x >= 0 for x in row[7:]), 'sdk-baseline')
        else:
            sdk_require(len(row) == 5 and stat.S_ISDIR(row[3]), 'sdk-baseline')
        if name != '.':
            parent = name.rpartition('/')[0] or '.'
            sdk_require(entries.get(parent, (None,))[0] == 'directory', 'sdk-baseline')
    sdk_require('.knownPackages' not in entries, 'sdk-preexisting-state')
    sdk_layout(entries)


def sdk_input_delta(before, after):
    sdk_require(all(after.get(p) == row for p, row in before.items()), 'sdk-input-changed')
    sdk_require(set(after) - set(before) == {'.knownPackages'}, 'sdk-unexpected-additions')


def sdk_generation(before, root, after, witness):
    """Check a local write witness, not an authenticated or independent receipt.

    Caller collects the JFR event from the isolated process and binds the file's
    recorded post-event snapshot. A forged consistent witness is not detectable
    on a compromised host; this route can never qualify an artifact.
    """
    row = after.get('.knownPackages')
    sdk_require(row is not None and row[0] == 'file' and row[5] == 16
                and row[3] == (stat.S_IFREG | (0o666 if os.name == 'nt' else 0o644)),
                'sdk-state-format')
    expected = hashlib.md5(''.join(str(Path(root) / p) for p in SDK_PACKAGES).encode('utf-8')).digest()
    sdk_require(row[6] == hashlib.sha256(expected).hexdigest(), 'sdk-state-content')
    sdk_require(type(witness) is dict and set(witness) ==
                {'schema', 'trust', 'root', 'writer', 'repository_sha256', 'started_ns',
                 'finished_ns', 'exit', 'bytes_written', 'state', 'stack'}
                and type(witness['schema']) is int and witness['schema'] == 1
                and witness['trust'] == 'UNTRUSTED', 'sdk-witness')
    sdk_require(witness['root'] == str(Path(root)) and witness['writer'] == SDK_WRITER
                and witness['repository_sha256'] == SDK_REPOSITORY_SHA256
                and witness['stack'] == [SDK_WRITER,
                    'com.android.repository.impl.manager.LocalRepoLoaderImpl.getPackages']
                and type(witness['exit']) is int and witness['exit'] == 0
                and type(witness['bytes_written']) is int and witness['bytes_written'] == 16,
                'sdk-writer')
    sdk_require(type(witness['started_ns']) is int and type(witness['finished_ns']) is int
                and before['captured_ns'] <= witness['started_ns'] <= row[7]
                <= witness['finished_ns'] <= time.time_ns(), 'sdk-event-time')
    sdk_require(witness['state'] == row, 'sdk-state-substituted')


def inspect_sdk_generation(before, root, witness):
    """Read-only API, separate from both APK verifiers and every admission path."""
    sdk_baseline(before, root)
    after = sdk_scan(root)
    sdk_input_delta(before['entries'], after)
    sdk_generation(before, root, after, witness)
    return {'original_inputs_unchanged': True, 'generated_state_observed': True,
            'whole_sdk_unchanged': False, 'trust': 'UNTRUSTED', 'artifact_admission': False}


def sdk_state_tests():
    import copy
    from unittest.mock import patch
    with tempfile.TemporaryDirectory(prefix='pdva-sdk-state-') as temp:
        root = Path(temp) / 'sdk'
        for p in SDK_PACKAGES:
            (root / p).mkdir(parents=True)
            (root / p / 'package.xml').write_bytes(b'fixture, not executable tooling')
        (root / 'licenses').mkdir()
        (root / 'licenses/fixture').write_bytes(b'license fixture')
        (root / 'platforms/android-37.0/empty').mkdir()
        before = sdk_capture(root)
        started = time.time_ns()
        state = root / '.knownPackages'
        state.write_bytes(hashlib.md5(''.join(str(root / p) for p in SDK_PACKAGES).encode()).digest())
        # Synthetic fixture clock/mode, not an alteration of retained evidence.
        # Avoid filesystem timestamp granularity and ambient umask assumptions.
        state.chmod(0o666 if os.name == 'nt' else 0o644)
        os.utime(state, ns=(started, started))
        after = sdk_scan(root)
        witness = dict(schema=1, trust='UNTRUSTED', root=str(root), writer=SDK_WRITER,
                       repository_sha256=SDK_REPOSITORY_SHA256, started_ns=started,
                       finished_ns=time.time_ns(), exit=0, bytes_written=16,
                       state=after['.knownPackages'], stack=[SDK_WRITER,
                           'com.android.repository.impl.manager.LocalRepoLoaderImpl.getPackages'])
        require(inspect_sdk_generation(before, root, witness)['artifact_admission'] is False,
                'SDK observation cannot admit artifacts')
        cases = []
        def case(name, code, detector, b=None, a=None, w=None):
            cases.append((name, code, detector, b if b is not None else before,
                          a if a is not None else after, w if w is not None else witness))
        for p in before['entries']:
            a = after.copy(); del a[p]
            case('deleted-' + p, 'sdk-input-changed', 'sdk_input_delta', a=a)
        for index, value in ((3, stat.S_IFREG | 0o400), (5, 1), (6, '0' * 64), (2, 999)):
            a = after.copy(); row = list(a['licenses/fixture']); row[index] = value
            a['licenses/fixture'] = tuple(row)
            case('changed-' + str(index), 'sdk-input-changed', 'sdk_input_delta', a=a)
        for name in ('extra', 'licenses/hidden', 'platforms/android-37.0/empty/addition'):
            a = after.copy(); a[name] = after['licenses/fixture']
            case(name, 'sdk-unexpected-additions', 'sdk_input_delta', a=a)
        a = after.copy(); del a['.knownPackages']
        case('missing-state', 'sdk-unexpected-additions', 'sdk_input_delta', a=a)
        b = copy.deepcopy(before); b['entries']['.knownPackages'] = after['.knownPackages']
        case('preexisting', 'sdk-preexisting-state', 'sdk_baseline', b=b)
        for field, value in (('trust', 'APPROVED'), ('root', str(root / 'other')), ('schema', 2)):
            b = copy.deepcopy(before); b[field] = value
            case('baseline-' + field, 'sdk-baseline', 'sdk_baseline', b=b)
        for field, value, code in (
            ('writer', 'unknown', 'sdk-writer'), ('repository_sha256', '0' * 64, 'sdk-writer'),
            ('stack', [], 'sdk-writer'), ('exit', 1, 'sdk-writer'), ('bytes_written', 0, 'sdk-writer'),
            ('root', str(root / 'other'), 'sdk-writer'), ('trust', 'APPROVED', 'sdk-witness'),
            ('started_ns', time.time_ns() + 10**12, 'sdk-event-time'),
            ('finished_ns', time.time_ns() + 10**12, 'sdk-event-time'),
            ('state', (), 'sdk-state-substituted')):
            w = witness.copy(); w[field] = value
            case('witness-' + field, code, 'sdk_generation', w=w)
        case('missing-witness', 'sdk-witness', 'sdk_generation', w={})
        for index, value, code in ((5, 0, 'sdk-state-format'), (3, stat.S_IFREG | 0o777, 'sdk-state-format'),
                                   (6, '0' * 64, 'sdk-state-content')):
            a = after.copy(); row = list(a['.knownPackages']); row[index] = value
            a['.knownPackages'] = tuple(row)
            case('malformed-state-' + str(index), code, 'sdk_generation', a=a)
        def reject(fn, b, w, code, name):
            try:
                fn(b, root, w)
            except SdkStateRejection as error:
                require(str(error) == code, 'wrong SDK rejection: ' + name)
            else:
                raise AssertionError('SDK negative accepted: ' + name)
        for name, code, detector, b, a, w in cases:
            # Remove the actual called detector; require acceptance, then the
            # original negative assertion must fail for exactly that reason.
            namespace = globals().copy()
            node = ast.parse(inspect.getsource(globals()[detector])).body[0]
            node.body = [ast.Pass()]
            exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])),
                         '<sdk-detector-removal>', 'exec'), namespace)
            with patch.dict(globals(), sdk_scan=lambda unused, a=a: a):
                reject(inspect_sdk_generation, b, w, code, name)
            # Test the removed layer directly as well: overlapping downstream
            # checks can still reject missing/pre-existing state. They must not
            # be disabled merely to make an end-to-end mutant appear effective.
            def invoke(fn):
                if detector == 'sdk_baseline':
                    return lambda b, root, w: fn(b, root)
                if detector == 'sdk_input_delta':
                    return lambda b, root, w: fn(b['entries'], a)
                return lambda b, root, w: fn(b, root, a, w)
            reject(invoke(globals()[detector]), b, w, code, name)
            mutant = invoke(namespace[detector])
            mutant(b, root, w)
            try:
                reject(mutant, b, w, code, name)
            except AssertionError as error:
                require(type(error) is AssertionError and str(error) == 'SDK negative accepted: ' + name,
                        'wrong SDK removal failure')
            else:
                raise AssertionError('ineffective SDK detector removal')
        # A real input mutation must be found by a fresh scan. Replacing scanning
        # with the cached post-event tree admits it and breaks the same oracle.
        target = root / 'licenses/fixture'
        target.write_bytes(b'changed fixture')
        reject(inspect_sdk_generation, before, witness, 'sdk-input-changed', 'live input')
        with patch.dict(globals(), sdk_scan=lambda unused: after):
            inspect_sdk_generation(before, root, witness)
            try:
                reject(inspect_sdk_generation, before, witness, 'sdk-input-changed', 'live input')
            except AssertionError as error:
                require(type(error) is AssertionError and str(error) == 'SDK negative accepted: live input',
                        'wrong cached-scan removal failure')
            else:
                raise AssertionError('cached-scan removal survived')
        # Fresh baseline for subsequent fixtures only; no real evidence repaired.
        before['entries'] = {p: r for p, r in sdk_scan(root).items() if p != '.knownPackages'}
        # Real filesystem controls, distinct from synthetic manifest mutations.
        state.write_bytes(b'x' * 16)
        reject(inspect_sdk_generation, before, witness, 'sdk-state-content', 'real malformed')
        state.unlink()
        os.link(root / 'licenses/fixture', state)
        reject(inspect_sdk_generation, before, witness, 'sdk-link-or-type', 'real hardlink')
        state.unlink()
        if os.name != 'nt':
            state.symlink_to(root / 'licenses/fixture')
            reject(inspect_sdk_generation, before, witness, 'sdk-link-or-type', 'real symlink')
            state.unlink()
        else:
            # Windows symlinks need host privileges; exercise the actual lstat
            # reparse detector without requesting those privileges.
            s = (root / 'licenses').lstat()
            class Reparse:
                st_mode = s.st_mode
                st_file_attributes = 0x400
            original = Path.lstat
            with patch.object(Path, 'lstat', lambda p: Reparse() if p == root / 'licenses' else original(p)):
                reject(inspect_sdk_generation, before, witness, 'sdk-link-or-type', 'reparse stat')
        print(f'PASS: SDK state positive; {len(cases)} specific negatives / effective detector removals; '
              'live-input/cached-scan removal and real content/hardlink controls; no artifact admission')


def sdk_cache_integrity_tests():
    """Filesystem fixtures, not Android library/runtime or provenance evidence."""
    def rejected(fn, code):
        try:
            fn()
        except SdkStateRejection as error:
            require(str(error) == code, 'wrong cache-integrity rejection')
        else:
            raise AssertionError('cache-integrity negative accepted')

    def removed(name):
        namespace = globals().copy()
        node = ast.parse(inspect.getsource(globals()[name])).body[0]
        node.body = [ast.Pass()]
        exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])),
                     '<cache-integrity-removal>', 'exec'), namespace)
        return namespace[name]

    def removal_fails(fn, code):
        fn()  # Actual removed detector must accept; arbitrary exceptions fail.
        try:
            rejected(fn, code)
        except AssertionError as error:
            require(type(error) is AssertionError and str(error) == 'cache-integrity negative accepted',
                    'wrong cache-integrity removal failure')
        else:
            raise AssertionError('ineffective cache-integrity removal')

    with tempfile.TemporaryDirectory(prefix='pdva-cache-integrity-') as temp:
        root = Path(temp) / 'sdk'
        for p in SDK_PACKAGES:
            (root / p).mkdir(parents=True)
            (root / p / 'package.xml').write_bytes(b'original XML fixture')
        (root / 'licenses').mkdir()
        # Scanner coverage includes inputs that package discovery need not read.
        payload = root / SDK_PACKAGES[0] / '.hidden-input'
        payload.write_bytes(b'original binary fixture')
        before = sdk_capture(root)
        state = root / '.knownPackages'
        expected = hashlib.md5(''.join(str(root / p) for p in SDK_PACKAGES).encode()).digest()
        for raw in (expected, b'', expected[:7], b'x' * 16):
            state.write_bytes(raw)
            rejected(lambda: sdk_capture(root), 'sdk-preexisting-state')
            removal_fails(lambda: removed('sdk_capture')(root), 'sdk-preexisting-state')
        state.unlink()
        state.mkdir()
        rejected(lambda: sdk_capture(root), 'sdk-preexisting-state')
        removal_fails(lambda: removed('sdk_capture')(root), 'sdk-preexisting-state')
        state.rmdir()
        state.write_bytes(expected)
        for path in (root / SDK_PACKAGES[0] / 'package.xml', payload):
            # Each disposable mutation gets its own pre-operation capture, so
            # restoring an earlier fixture's bytes cannot supply a false positive.
            state.unlink()
            before = sdk_capture(root)
            state.write_bytes(expected)
            stamp = path.stat()
            original = path.read_bytes()
            path.write_bytes(b'X' + original[1:])
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            after = sdk_scan(root)
            require(path.stat().st_mtime_ns == stamp.st_mtime_ns and state.read_bytes() == expected,
                    'cache-integrity fixture must retain timestamp and path digest')
            rejected(lambda: inspect_sdk_generation(before, root, {}), 'sdk-input-changed')
            # Isolate content: retain every original field except the measured
            # changed SHA-256. This is a manifest control, not runtime evidence.
            projected = dict(before['entries'])
            relative = path.relative_to(root).as_posix()
            row = list(projected[relative]); row[6] = after[relative][6]
            projected[relative] = tuple(row)
            projected['.knownPackages'] = after['.knownPackages']
            rejected(lambda: sdk_input_delta(before['entries'], projected), 'sdk-input-changed')
            removal_fails(lambda: removed('sdk_input_delta')(before['entries'], projected), 'sdk-input-changed')
            path.write_bytes(original)
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        # Cache substitution is separately checked even with matching bytes.
        observed = sdk_scan(root)['.knownPackages']
        state.rename(root / 'retained-cache')
        state.write_bytes(expected)
        replacement = sdk_scan(root)['.knownPackages']
        require(replacement[1:3] != observed[1:3], 'cache replacement must have distinct identity')
        witness = dict(schema=1, trust='UNTRUSTED', root=str(root), writer=SDK_WRITER,
                       repository_sha256=SDK_REPOSITORY_SHA256, started_ns=before['captured_ns'],
                       finished_ns=time.time_ns(), exit=0, bytes_written=16, state=observed,
                       stack=[SDK_WRITER, 'com.android.repository.impl.manager.LocalRepoLoaderImpl.getPackages'])
        rejected(lambda: sdk_generation(before, root, {'.knownPackages': replacement}, witness),
                 'sdk-state-substituted')
        removal_fails(lambda: removed('sdk_generation')(before, root, {'.knownPackages': replacement}, witness),
                      'sdk-state-substituted')
    print('PASS: cache integrity fixtures; 8 specific negatives / effective detector removals; '
          'timestamp-preserved XML/hidden-input changes and same-byte cache substitution; no library-runtime claim')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--java-home', type=Path)
    parser.add_argument('--android-jar', type=Path)
    parser.add_argument('--apk', type=Path)
    parser.add_argument('--unsigned-pair', nargs=2, type=Path)
    parser.add_argument('--unsigned-source-ref')
    parser.add_argument('--unsigned-executions', type=Path, help='private local observations; not authenticated receipts')
    parser.add_argument('--signed-pair', nargs=2, type=Path,
                        help='read-only preliminary checks; real admission remains unavailable and exits nonzero')
    parser.add_argument('--build-receipts', type=Path, help='private untrusted claim packet; never grants approval')
    source_mode = parser.add_mutually_exclusive_group()
    source_mode.add_argument('--verify-source-baseline', action='store_true',
                             help='recompute the pinned public evidence from the exact base Git object')
    source_mode.add_argument('--verify-readme-update', action='store_true',
                             help='recompute the exact reviewed README-only transition without changing historical pins')
    source_mode.add_argument('--verify-merge-policy-update', action='store_true',
                             help='audit immutable previous ADR admission and exact policy replacement')
    source_mode.add_argument('--verify-adr-update', action='store_true',
                             help='audit immutable prior source and exact current ADR addition')
    source_mode.add_argument('--check-prospective-checkout',
                             help='verify only the exact ADR-0007 Git identity; confers no build authority')
    source_mode.add_argument('--check-source-ref',
                             help='check an existing local commit for the exact proposed source delta only')
    args = parser.parse_args()
    if args.check_prospective_checkout is not None:
        require(not any(value for key, value in vars(args).items() if key != 'check_prospective_checkout'),
                'checkout identity check is source-only')
        commit = git_source('rev-parse', '--verify', '--end-of-options',
                            args.check_prospective_checkout + '^{commit}').decode().strip()
        check_build_checkout(commit)
        print('PASS: exact ADR-0007 prospective checkout identity only; build remains blocked')
        return
    if args.verify_adr_update or args.verify_merge_policy_update:
        require(not (args.unsigned_pair or args.unsigned_source_ref or args.unsigned_executions
                     or args.signed_pair or args.build_receipts or args.java_home
                     or args.android_jar or args.apk), 'ADR audit is source-only')
        if args.verify_merge_policy_update:
            verify_merge_policy_update()
        else:
            verify_adr_update()
        return
    if args.unsigned_pair:
        try:
            qualification_require(args.unsigned_source_ref and args.unsigned_executions
                                  and not (args.signed_pair or args.build_receipts or args.java_home
                                           or args.android_jar or args.apk or args.verify_source_baseline
                                           or args.check_source_ref or args.verify_readme_update), 'unsigned-options')
            compare_unsigned_pair(args.unsigned_pair, args.unsigned_source_ref, read_build_receipts(args.unsigned_executions))
        except QualificationRejection as failure:
            print('FAIL/Unknown unsigned observation: ' + str(failure))
            raise SystemExit(1) from None
        except (OSError, ValueError, TypeError, KeyError, AssertionError, struct.error, subprocess.SubprocessError):
            print('FAIL/Unknown unsigned observation: inspection-unavailable')
            raise SystemExit(1) from None
        return
    require(not (args.unsigned_source_ref or args.unsigned_executions), 'unsigned options require unsigned pair')
    if args.verify_readme_update:
        require(not (args.signed_pair or args.build_receipts or args.java_home or args.android_jar or args.apk),
                'README audit cannot build/inspect packages')
        verify_readme_update()
        return
    if args.signed_pair:
        try:
            qualification_require(not (args.java_home or args.android_jar or args.apk or args.verify_source_baseline
                                       or args.check_source_ref), 'incompatible-qualification-options')
            qualify_signed_pair(args.signed_pair, read_build_receipts(args.build_receipts) if args.build_receipts else None)
        except QualificationRejection as failure:
            print('NOT QUALIFIED: ' + str(failure) + '; admission NOT RUN / Unknown')
            raise SystemExit(1) from None
        except (OSError, ValueError, AssertionError, struct.error, subprocess.SubprocessError, RecursionError):
            print('NOT QUALIFIED: inspection-unavailable; admission NOT RUN / Unknown')
            raise SystemExit(1) from None
        raise SystemExit('NOT QUALIFIED: no admission result')
    require(args.build_receipts is None, 'build receipts require signed pair')
    if args.verify_source_baseline or args.check_source_ref:
        require(not (args.java_home or args.android_jar or args.apk), 'source-only options cannot build/inspect packages')
        ref = SOURCE_BASE if args.verify_source_baseline else args.check_source_ref
        commit = git_source('rev-parse', '--verify', '--end-of-options', ref + '^{commit}').decode().strip()
        if args.check_source_ref and commit == BUILD_CHECKOUT:
            check_build_checkout(commit)
            print('PASS: exact ADR-0006 registered source; build remains blocked')
            return
        snapshot = committed_source(commit)
        if args.verify_source_baseline:
            check_source_modes(snapshot)
            require(snapshot[BUILD_PATH][1] == BASE_BUILD, 'baseline module bytes')
            require(protected_evidence(snapshot) == PROTECTED, 'baseline protected evidence')
            print('PASS: public baseline Git blobs/modes recomputed (not independent authentication)')
        else:
            verify_qualification(snapshot, (SOURCE_BASE, PROTECTED.copy()))
            print('PASS: exact proposed source delta only; independent review and qualification still required')
        return
    preparation_controls()
    adr_update_tests()
    companion_source_tests()
    readme_update_tests()
    metadata_package_tests()
    signed_qualification_tests()
    unsigned_pair_tests()
    sdk_state_tests()
    sdk_cache_integrity_tests()
    source_policy()
    adapter = (JAVA / 'AndroidOps.java').read_text()
    manifest = (MODULE / 'src/main/AndroidManifest.xml').read_text()
    for mutation in ('rwx', 'permission'):
        try:
            source_policy(adapter=adapter.replace('OsConstants.PROT_READ | OsConstants.PROT_WRITE,',
                'OsConstants.PROT_READ | OsConstants.PROT_WRITE | OsConstants.PROT_EXEC,') if mutation == 'rwx' else None,
                manifest=manifest.replace('<application ', '<uses-permission android:name="android.permission.INTERNET"/><application ')
                if mutation == 'permission' else None)
        except AssertionError as failure:
            require(str(failure) == ('bounded split RW/RX mappings' if mutation == 'rwx' else 'no permissions/components'),
                    'specific mutation rejection')
        else:
            raise AssertionError('unsafe mutation accepted')
    print('PASS: source policy; RWX and INTERNET negative controls rejected')
    if args.java_home:
        jvm_tests(args.java_home, args.android_jar)
    if args.apk:
        package_policy(args.apk)


if __name__ == '__main__':
    main()
