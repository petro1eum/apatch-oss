"""Source-bound OSS verification inventory (RFP-046).

Collect complete verification evidence and classify its explicitly named scope.
Existing tests and native conformance remain authoritative; a scoped result never
grants release approval or external-service acceptance.

The canonical Avatar contract is bundled as ``apatch._vendor.avatar_contract``
(owner decision 2026-09-26), so no test or requirement failure may be waived as an
absent Avatar peer. The Avatar profile proves the vendored bytes equal the canonical
checkout at the commit pinned in the vendored ``UPSTREAM.json``.
"""
from __future__ import annotations

import ast
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET


SCHEMA = "apatch.oss-verification-inventory.v2"
RUNTIME_ROOTS = ("apatch", "apatch_search_workflows")
# Only genuinely optional public dependencies may explain a skip. The Avatar
# contract is bundled, so it can never explain a failure, skip or requirement.
DEPENDENCIES = {"tree_sitter_java"}
FIELDS = {
    "schema", "qualification_scope", "provenance", "runtime_files", "source_files",
    "existing_optional_skips", "unproven_external_specs",
}
VENDORED_CONTRACT = "apatch/_vendor/avatar_contract"
VENDORED_UPSTREAM = VENDORED_CONTRACT + "/UPSTREAM.json"
VENDOR_REWRITE = {
    "pattern": r"^(\s*)from avatar_contract(\.| )",
    "replacement": r"\1from apatch._vendor.avatar_contract\2",
}


class InventoryError(ValueError):
    """Missing, ambiguous, changed or unsupported verification input."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _exact_fields(value, expected, label):
    if not isinstance(value, dict) or set(value) != set(expected):
        raise InventoryError("unexpected fields: " + label)


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise InventoryError("missing text: " + label)


def _digest(value):
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise InventoryError("invalid SHA-256")


def _relative_path(value):
    _text(value, "path")
    path = PurePosixPath(value)
    if (path.is_absolute() or path.as_posix() != value or ".." in path.parts
            or any(character in value for character in "\\:*?[]\n\r\0")):
        raise InventoryError("not an exact repository path: " + value)
    return path


def _unique_rows(rows, key, fields, label):
    if not isinstance(rows, list) or not rows:
        raise InventoryError("empty or malformed declaration: " + label)
    seen = set()
    for row in rows:
        _exact_fields(row, fields, label)
        _text(row[key], key)
        if row[key] in seen:
            raise InventoryError("duplicate declaration: " + row[key])
        seen.add(row[key])
    return rows


def _node_path(node):
    parts = node.split("::")
    path = _relative_path(parts[0]).as_posix()
    if not path.startswith("tests/") or not path.endswith(".py"):
        raise InventoryError("not a test path: " + node)
    if len(parts) < 2 or any(not re.fullmatch(r"[A-Za-z_]\w*", part) for part in parts[1:]):
        raise InventoryError("not an exact test identity: " + node)
    return path


def _dependency(value):
    if value not in DEPENDENCIES:
        raise InventoryError("unknown optional dependency")


def validate_inventory(inventory):
    """Validate the closed schema without importing or installing any peer."""
    _exact_fields(inventory, FIELDS, "inventory")
    if (inventory["schema"] != SCHEMA
            or inventory["qualification_scope"] != "declarations_only_not_profile_acceptance"):
        raise InventoryError("unsupported inventory schema or acceptance claim")
    provenance = inventory["provenance"]
    _exact_fields(provenance, {"public_commit", "full_junit_sha256", "conformance_sha256"}, "provenance")
    if not isinstance(provenance["public_commit"], str) or re.fullmatch(r"[0-9a-f]{40}", provenance["public_commit"]) is None:
        raise InventoryError("invalid public source commit")
    _digest(provenance["full_junit_sha256"])
    _digest(provenance["conformance_sha256"])
    for group in ("runtime_files", "source_files"):
        if not isinstance(inventory[group], dict) or not inventory[group]:
            raise InventoryError("empty source hash map: " + group)
        for name, digest in inventory[group].items():
            _relative_path(name)
            _digest(digest)
            if group == "runtime_files" and not any(name.startswith(root + "/") for root in RUNTIME_ROOTS):
                raise InventoryError("invalid runtime path: " + name)
    skips = _unique_rows(inventory["existing_optional_skips"], "node",
                         {"node", "dependency", "reason"}, "skip")
    referenced = set()
    for row in skips:
        _dependency(row["dependency"])
        _text(row["reason"], "dependency reason")
        referenced.add(_node_path(row["node"]))
    unproven = _unique_rows(inventory["unproven_external_specs"], "spec", {"spec", "reason"}, "unproven")
    if len(unproven) != 1 or unproven[0]["spec"] != "SPEC-AVATAR-CONTRACT-1":
        raise InventoryError("unreviewed external specification")
    _text(unproven[0]["reason"], "external specification reason")
    referenced.add("docs/specs/SPEC-AVATAR-CONTRACT-1.md")
    if set(inventory["source_files"]) != referenced:
        raise InventoryError("missing or unexplained classified source hashes")
    return inventory


def _read_source(source, name):
    path = source.joinpath(*_relative_path(name).parts)
    # No symlink, including a parent directory, may supply reviewed source bytes.
    current = source
    for part in PurePosixPath(name).parts:
        current = current / part
        if current.is_symlink():
            raise InventoryError("symlinked verification input: " + name)
    if not path.is_file():
        raise InventoryError("missing verification input: " + name)
    return path.read_bytes()


def _test_exists(content, node):
    parts = node.split("::")[1:]
    body = ast.parse(content).body
    for part in parts:
        matches = [item for item in body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                   and item.name == part]
        if len(matches) != 1:
            raise InventoryError("missing or ambiguous test identity: " + node)
        body = matches[0].body


def verify_inventory_source(inventory, source):
    """Reject changed bytes, missing/new runtime files and stale selectors."""
    validate_inventory(inventory)
    source = Path(source).resolve(strict=True)
    runtime = set()
    for root in RUNTIME_ROOTS:
        directory = source / root
        if not directory.is_dir() or directory.is_symlink():
            raise InventoryError("missing or substituted runtime root: " + root)
        for path in directory.rglob("*"):
            if path.is_symlink():
                raise InventoryError("symlinked runtime member")
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
                runtime.add(path.relative_to(source).as_posix())
    if runtime != set(inventory["runtime_files"]):
        raise InventoryError("runtime inventory changed")
    contents = {}
    for group in ("runtime_files", "source_files"):
        for name, digest in inventory[group].items():
            content = _read_source(source, name)
            if sha256(content) != digest:
                raise InventoryError("changed verification input: " + name)
            contents[name] = content
    for row in inventory["existing_optional_skips"]:
        _test_exists(contents[row["node"].split("::")[0]], row["node"])
    bundled_contract_pin(source)
    return {"inventory_validated": True, "profile_passed": False,
            "qualification_scope": "declarations_only_not_profile_acceptance",
            "release_authorized": False, "external_acceptance": "not_checked",
            "pinned_runtime_files": len(runtime), "pinned_classified_files": len(inventory["source_files"])}


def _unique_json(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InventoryError("duplicate JSON key: " + key)
        result[key] = value
    return result


def load_inventory(path):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_unique_json)
    except (OSError, ValueError) as exc:
        raise InventoryError("cannot read inventory: " + str(exc)) from exc
    return validate_inventory(value)


OBSERVER = r'''
"""Observe the complete pytest run without deselecting or modifying any test."""
import importlib.util
import json
import os
from pathlib import Path
import pytest

data = {"run_id": os.environ["APATCH_OSS_RUN_ID"], "collected": [], "deselected": [],
        "collection_skips": {}, "collection_errors": [], "outcomes": {}, "finished": False}

def pytest_collection_finish(session):
    data["collected"] = [item.nodeid for item in session.items]
    option = session.config.option
    data["selection"] = {"args": list(session.config.args), "keyword": option.keyword,
                         "markexpr": option.markexpr, "maxfail": option.maxfail,
                         "collectonly": option.collectonly, "ignore": option.ignore,
                         "ignore_glob": option.ignore_glob, "deselect": option.deselect}
    data["dependencies"] = {name: importlib.util.find_spec(name) is not None
                            for name in ("avatar_contract", "tree_sitter_java", "trustchain", "mcp", "cryptography")}

def pytest_deselected(items):
    data["deselected"].extend(item.nodeid for item in items)

def pytest_collectreport(report):
    if report.skipped:
        data["collection_skips"][report.nodeid] = str(report.longrepr)
    elif report.failed:
        data["collection_errors"].append(report.nodeid)

def pytest_runtest_logreport(report):
    node = report.nodeid
    if report.failed:
        data["outcomes"][node] = {"outcome": "failed", "phase": report.when,
                                  "message": str(report.longrepr.reprcrash.message),
                                  "output": str(report.longrepr)}
    elif report.skipped and data["outcomes"].get(node, {}).get("outcome") != "failed":
        data["outcomes"][node] = {"outcome": "skipped", "phase": report.when,
                                  "message": str(report.longrepr)}
    elif report.when == "call" and node not in data["outcomes"]:
        data["outcomes"][node] = {"outcome": "passed", "phase": "call"}

@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    data.update(finished=True, exit_code=int(exitstatus))
    Path(os.environ["APATCH_OSS_OBSERVATION"]).write_text(json.dumps(data, indent=2) + "\n")
'''


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_unique_json)
    except (OSError, ValueError) as exc:
        raise InventoryError("missing or malformed evidence: " + str(path)) from exc


def write_json(path, value):
    Path(path).write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def public_files(source):
    manifest_path = source / "PUBLIC-SOURCE-MANIFEST.json"
    manifest = read_json(manifest_path)
    if manifest.get("private_git_history_included") is not False:
        raise InventoryError("requires a reviewed public source manifest")
    rows = manifest.get("files")
    if not isinstance(rows, list) or not rows:
        raise InventoryError("empty public source manifest")
    files = {}
    for row in rows:
        name = _relative_path(row["path"]).as_posix()
        if name in files or name == "PUBLIC-SOURCE-MANIFEST.json" or name.startswith((".git/", ".trustchain/", "apatch_pro/")):
            raise InventoryError("unsafe or duplicate public source member")
        _digest(row["sha256"])
        content = _read_source(source, name)
        if sha256(content) != row["sha256"]:
            raise InventoryError("public source manifest drift: " + name)
        files[name] = row["sha256"]
    files["PUBLIC-SOURCE-MANIFEST.json"] = sha256(manifest_path.read_bytes())
    return files



# The v3 source judge verifies real public Git ancestry. Import only a commit
# available from the public OSS repository, never the local repository's object
# directory, configuration, workspaces, keys, hooks or private/dangling refs.
PUBLIC_SOURCE_REPOSITORY = "https://github.com/petro1eum/apatch-oss.git"
PUBLIC_INSTALLED_SCHEMAS = {"apatch.public-source.v" + str(i) for i in (3, 4, 5, 6, 7, 8, 9)}


def _snapshot_public_provenance(source, destination):
    manifest = read_json(source / "PUBLIC-SOURCE-MANIFEST.json")
    if manifest.get("schema") not in PUBLIC_INSTALLED_SCHEMAS:
        return
    source_058 = None
    if manifest["schema"] == "apatch.public-source.v9":
        source_058 = manifest.get("reviewed_source_commit")
        if (not isinstance(source_058, str) or not re.fullmatch(r"[0-9a-f]{40}", source_058)
                or manifest["baseline_commit"] != "b2e45cea8bee93e070f55d8eaea2646b3d54d5ec"):
            raise InventoryError("invalid 0.8.58 source provenance")
        manifest = manifest["historical_public_source"]["manifest"]
        if manifest.get("schema") != "apatch.public-source.v8" or manifest.get("version") != "0.8.57":
            raise InventoryError("invalid 0.8.58 baseline")
    source_057 = None
    if manifest["schema"] == "apatch.public-source.v8":
        source_057 = manifest.get("reviewed_source_commit")
        if (not isinstance(source_057, str) or not re.fullmatch(r"[0-9a-f]{40}", source_057)
                or manifest["baseline_commit"] != "d94985d757dce3d0e6cf2150dd2c0023f484561e"):
            raise InventoryError("invalid 0.8.57 source provenance")
        manifest = manifest["historical_public_source"]["manifest"]
        if manifest.get("schema") != "apatch.public-source.v7" or manifest.get("version") != "0.8.56":
            raise InventoryError("invalid 0.8.57 baseline")
    source_056 = None
    if manifest["schema"] == "apatch.public-source.v7":
        source_056 = manifest.get("reviewed_source_commit")
        if (not isinstance(source_056, str) or not re.fullmatch(r"[0-9a-f]{40}", source_056)
                or manifest["baseline_commit"] != "c362c012c4b93a24030222305dec08bb37a55c8c"):
            raise InventoryError("invalid 0.8.56 source provenance")
        manifest = manifest["historical_public_source"]["manifest"]
        if manifest.get("schema") != "apatch.public-source.v6" or manifest.get("version") != "0.8.55":
            raise InventoryError("invalid 0.8.56 baseline")
    source_055 = None
    if manifest["schema"] == "apatch.public-source.v6":
        source_055 = manifest.get("reviewed_source_commit")
        if (not isinstance(source_055, str) or not re.fullmatch(r"[0-9a-f]{40}", source_055)
                or manifest["baseline_commit"] != "d64fbc965d9fe130259cdf434403a696c67d4616"):
            raise InventoryError("invalid 0.8.55 source provenance")
        manifest = manifest["historical_public_source"]["manifest"]
    is_stabilization = manifest.get("schema") in {"apatch.public-source.v4", "apatch.public-source.v5"}
    if is_stabilization:
        # Fetch only the already-public baseline; reviewed current bytes remain
        # independently bound by the v4 judge and full installed profile.
        historical = manifest["historical_public_source"]
        if historical["public_commit"] != "a06a47d5059029d5016f925af988e1fcf4a981c3":
            raise InventoryError("unreviewed stabilization baseline")
        manifest = historical["manifest"]
    binding = manifest.get("contract_intake_source")
    if not isinstance(binding, dict) or binding.get("schema") != "apatch.public-intake-source.v1":
        raise InventoryError("missing public intake provenance")
    anchor = binding.get("source_commit")
    if not isinstance(anchor, str) or re.fullmatch(r"[0-9a-f]{40}", anchor) is None:
        raise InventoryError("invalid public intake source commit")
    options = ["-c", "credential.helper=", "-c", "core.hooksPath=/dev/null"]
    environment = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    head = subprocess.run(["git", *options, "-C", str(source), "rev-parse", "--verify", "HEAD^{commit}"],
                          capture_output=True, text=True, timeout=30, env=environment)
    if head.returncode or re.fullmatch(r"[0-9a-f]{40}\n?", head.stdout) is None:
        raise InventoryError("public source checkout has no exact commit")
    commit = source_058 or source_057 or source_056 or source_055 or ("a06a47d5059029d5016f925af988e1fcf4a981c3" if is_stabilization else head.stdout.strip())
    ancestor = subprocess.run(["git", *options, "-C", str(source), "merge-base", "--is-ancestor", anchor, commit],
                              capture_output=True, timeout=30, env=environment)
    if ancestor.returncode:
        raise InventoryError("intake source is not an ancestor of public source")
    fetched = subprocess.run(["git", *options, "-C", str(destination), "fetch", "--quiet", "--no-tags",
                              "--no-write-fetch-head", PUBLIC_SOURCE_REPOSITORY, commit],
                             capture_output=True, timeout=180, env=environment)
    if fetched.returncode:
        raise InventoryError("source commit is unavailable from the public OSS repository")
    linked = subprocess.run(["git", *options, "-C", str(destination), "update-ref", "refs/heads/main", commit],
                            capture_output=True, timeout=30, env=environment)
    if linked.returncode:
        raise InventoryError("cannot bind public snapshot HEAD")
    actual = subprocess.run(["git", *options, "-C", str(destination), "merge-base", "--is-ancestor", anchor, "HEAD"],
                            capture_output=True, timeout=30, env=environment)
    if actual.returncode:
        raise InventoryError("public repository does not contain reviewed intake ancestry")


INTAKE_SUITE_BOOTSTRAP = r"""
import importlib.util
from pathlib import Path
import sys
import types
import pytest

# Expose only source-bound judge/support namespaces, not the source root.
# The SDK remains the byte-qualified installed package under this interpreter.
root = Path.cwd()
for name in ("tests", "scripts"):
    directory = root / name
    initializer = directory / "__init__.py"
    if initializer.is_file():
        spec = importlib.util.spec_from_file_location(name, initializer,
                                                     submodule_search_locations=[str(directory)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    elif directory.is_dir():
        module = types.ModuleType(name)
        module.__path__ = [str(directory)]
        sys.modules[name] = module
if __name__ == "__main__":
    # multiprocessing spawn replays this exact support bootstrap, not the SDK root.
    sys.modules["__main__"].__file__ = sys.argv[3]
    observer_path = Path(sys.argv[1])
    spec = importlib.util.spec_from_file_location("oss_profile_observer", observer_path)
    observer = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = observer
    spec.loader.exec_module(observer)
    raise SystemExit(pytest.main(["tests/", "-q", "-p", "no:cacheprovider",
                                  "--import-mode=importlib", "--junitxml=" + sys.argv[2]],
                                 plugins=[observer]))
"""


def intake_suite_command(output, plugin):
    bootstrap = plugin / "intake_suite_bootstrap.py"
    bootstrap.write_text(INTAKE_SUITE_BOOTSTRAP, encoding="utf-8")
    return [sys.executable, "-I", "-B", "-c", INTAKE_SUITE_BOOTSTRAP,
            str(plugin / "oss_profile_observer.py"), str(output / "suite.xml"), str(bootstrap)]

def snapshot_source(source, destination):
    """Copy only reviewed bytes; never clone ignored ledger, credentials or history."""
    files = public_files(source)
    destination.mkdir(parents=True, exist_ok=False)
    for name in files:
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        content = _read_source(source, name)
        if sha256(content) != files[name]:
            raise InventoryError("source changed while snapshotting: " + name)
        target.write_bytes(content)
        target.chmod((source / name).stat().st_mode & 0o777)
    subprocess.run(["git", "init", "-b", "main", str(destination)], check=True,
                   capture_output=True, timeout=30)
    _snapshot_public_provenance(source, destination)
    return files


def source_unchanged(source, files):
    for name, digest in files.items():
        if sha256(_read_source(source, name)) != digest:
            raise InventoryError("verification modified reviewed source: " + name)


def native_signer_fixture(directory):
    """Only a dedicated two-file export, never the maintainer's Secrets checkout."""
    root = Path(directory)
    pins = {
        "local/secrets-console/macos/BrokerSigningBudget.swift": "dc5e1d8aebb40721598f83452d9d9a01b25de5a108fd644aa2bb43bc693917df",
        "local/secrets-console/macos/BrokerSignerMain.swift": "668ef18329ed0b0f7a828fa27d415ee8b6b2bab420179d798412c6c0327ab908",
    }
    if not root.is_absolute() or root.is_symlink() or not root.is_dir():
        raise InventoryError("native signer fixture must be an isolated export")
    members = list(root.rglob("*"))
    expected = set(pins) | {"local", "local/secrets-console", "local/secrets-console/macos"}
    if ({p.relative_to(root).as_posix() for p in members} != expected
            or any(p.is_symlink() for p in members)
            or any((root / p).stat().st_nlink != 1 or sha256(_read_source(root, p)) != h
                   for p, h in pins.items())):
        raise InventoryError("native signer fixture does not match the reviewed input")
    return str(root.resolve())


def verification_environment(work):
    if os.environ.get("PYTEST_ADDOPTS") or os.environ.get("PYTEST_PLUGINS"):
        raise InventoryError("caller-provided pytest options/plugins are not a qualified full run")
    # Keep secrets, service destinations and user workspace registries out of QA.
    env = {key: os.environ[key] for key in ("LANG", "LC_ALL", "SYSTEMROOT") if key in os.environ}
    if fixture := os.environ.get("APATCH_OSS_SIGNER_FIXTURE"):
        env["SECRETS_SOURCE_ROOT"] = native_signer_fixture(fixture)
    private_home = work / "home"
    private_home.mkdir(exist_ok=True)
    env.update(HOME=str(private_home), USERPROFILE=str(private_home),
               PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", os.defpath),
               PYTHONIOENCODING="utf-8", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1",
               APATCH_WORKSPACE_REGISTRY=str(work / "workspaces.json"),
               APATCH_AVATAR_TRUST_POLICY=str(work / "absent-avatar-trust-policy.json"),
               PYTHONHASHSEED="0")
    return env


def _terminate_group(process):
    """Terminate only the process group created by run_capture."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass
        except PermissionError:
            # Darwin can return EPERM while reaping the last group member.
            # Only accept a vanished group after the leader has exited.
            if sys.platform != "darwin" or sig != signal.SIGKILL or process.returncode is None:
                raise
            time.sleep(0.05)
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                pass
            else:
                raise
        if sig == signal.SIGTERM:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
    process.wait(timeout=5)


def run_capture(command, *, cwd, env, output, label, timeout=1800):
    if os.name != "posix":
        raise InventoryError("qualification process-group isolation requires POSIX")
    if not 0 < timeout <= 7200:
        raise InventoryError("invalid verification timeout")
    started = time.time()
    # Pytest otherwise prunes unrelated runs in the user's shared temp directory.
    with (
        tempfile.TemporaryDirectory(prefix="apatch-qa-") as scratch,
        (output / (label + ".stdout")).open("xb") as stdout,
        (output / (label + ".stderr")).open("xb") as stderr,
    ):
        # Test workspaces must not inherit a repository or a parent's ledger.
        if any((parent / marker).exists() for parent in Path(scratch).resolve().parents
               for marker in (".git", ".apatch", ".trustchain")):
            raise InventoryError("choose a temporary directory outside a workspace")
        process = subprocess.Popen([str(arg) for arg in command], cwd=cwd,
                                   env=dict(env, TMPDIR=scratch),
                                   stdout=stdout, stderr=stderr, start_new_session=True)
        timed_out = False
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_group(process)
    result = {"command": [str(arg) for arg in command], "cwd": str(cwd),
              "exit_code": process.returncode, "timed_out": timed_out,
              "started_at": started, "finished_at": time.time()}
    write_json(output / (label + "-process.json"), result)
    return result


def suite_command(output):
    return [sys.executable, "-B", "-m", "pytest", "tests/", "-q", "-p", "no:cacheprovider",
            "-p", "oss_profile_observer", "--junitxml=" + str(output / "suite.xml")]


def contract_command():
    return [sys.executable, "-B", "-m", "apatch.cli", "conformance", "gate", "--live", "--ci-safe",
            "--exhaustive", "--jobs", "2", "--requirement-jobs", "1", "--json"]


def collect_suite(source, output, *, timeout=1800):
    output.mkdir(parents=True, exist_ok=False)
    plugin = output / "observer"
    plugin.mkdir()
    (plugin / "oss_profile_observer.py").write_text(OBSERVER, encoding="utf-8")
    env = verification_environment(output)
    run_id = uuid.uuid4().hex
    env.update(PYTHONPATH=str(plugin), APATCH_OSS_RUN_ID=run_id,
               APATCH_OSS_OBSERVATION=str(output / "observation.json"))
    manifest_path = source / "PUBLIC-SOURCE-MANIFEST.json"
    manifest = read_json(manifest_path) if manifest_path.is_file() else {}
    command = (intake_suite_command(output, plugin)
               if manifest.get("schema") in PUBLIC_INSTALLED_SCHEMAS else suite_command(output))
    process = run_capture(command, cwd=source, env=env, output=output, label="suite", timeout=timeout)
    if process["timed_out"]:
        raise InventoryError("full suite timed out; raw output retained")
    observation = read_json(output / "observation.json")
    validate_suite_observation(observation, output / "suite.xml", process, run_id)
    return observation, process


def validate_suite_observation(observation, junit, process, run_id):
    if (observation.get("run_id") != run_id or observation.get("finished") is not True
            or process.get("timed_out") or process.get("exit_code") not in (0, 1)
            or observation.get("exit_code") != process["exit_code"]):
        raise InventoryError("stale, interrupted or incomplete suite")
    selection = observation.get("selection", {})
    if (selection.get("args") != ["tests/"]
            or any(selection.get(key) for key in ("keyword", "markexpr", "maxfail", "collectonly", "ignore", "ignore_glob", "deselect"))
            or observation.get("deselected") or observation.get("collection_errors")):
        raise InventoryError("filtered or failed collection")
    collected = observation.get("collected", [])
    outcomes = observation.get("outcomes", {})
    if not collected or len(set(collected)) != len(collected) or set(collected) != set(outcomes):
        raise InventoryError("missing or duplicate executed test identities")
    if any(row.get("outcome") not in {"passed", "failed", "skipped"} for row in outcomes.values()):
        raise InventoryError("unknown test outcome")
    failed = sum(row["outcome"] == "failed" for row in outcomes.values())
    skipped = sum(row["outcome"] == "skipped" for row in outcomes.values()) + len(observation.get("collection_skips", {}))
    if process["exit_code"] != (1 if failed else 0):
        raise InventoryError("suite exit code does not match outcomes")
    try:
        suites = list(ET.parse(junit).iter("testsuite"))
        if len(suites) != 1:
            raise InventoryError("unexpected JUnit structure")
        counts = suites[0].attrib
        if (int(counts["errors"]) != 0 or int(counts["failures"]) != failed
                or int(counts["skipped"]) != skipped
                or int(counts["tests"]) != len(collected) + len(observation.get("collection_skips", {}))
                or len(list(suites[0].iter("testcase"))) != int(counts["tests"])):
            raise InventoryError("JUnit and complete-run observation disagree")
        from collections import Counter
        from _pytest.junitxml import mangle_test_address
        expected_cases = Counter()
        for node in collected + list(observation.get("collection_skips", {})):
            parts = mangle_test_address(node)
            expected_cases[(".".join(parts[:-1]), parts[-1])] += 1
        actual_cases = Counter((row.get("classname", ""), row.get("name", ""))
                               for row in suites[0].iter("testcase"))
        if actual_cases != expected_cases:
            raise InventoryError("JUnit test identities disagree with complete-run observation")
    except (OSError, ET.ParseError, KeyError, ValueError) as exc:
        raise InventoryError("malformed or inconsistent JUnit evidence") from exc


def expected_contract(source):
    from apatch.conformance import gated_specs, is_ci_safe, load_conformance_config
    from apatch.spec import parse_spec_file

    config = load_conformance_config(str(source))
    if not config.get("enabled"):
        raise InventoryError("standing contract must be enabled")
    result = {}
    for spec_id in gated_specs(str(source), config):
        parsed = parse_spec_file(str(source / "docs/specs" / (spec_id + ".md")))
        result[spec_id] = {row.id: row.verify for row in parsed.requirements if row.verify and is_ci_safe(row.verify)}
    if not result:
        raise InventoryError("empty standing contract")
    return result


def collect_contract(source, output, *, timeout=1800):
    output.mkdir(parents=True, exist_ok=False)
    expected = expected_contract(source)
    process = run_capture(contract_command(), cwd=source, env=verification_environment(output),
                          output=output, label="conformance", timeout=timeout)
    if process["timed_out"] or process["exit_code"] not in (0, 1):
        raise InventoryError("standing contract run incomplete; raw output retained")
    contract = read_json(output / "conformance.stdout")
    if type(contract.get("ok")) is not bool or process["exit_code"] != (0 if contract["ok"] else 1):
        raise InventoryError("standing contract exit code disagrees with raw verdict")
    write_json(output / "conformance.json", contract)
    validate_contract_observation(contract, expected)
    validate_contract_policy(source, contract)
    return contract, process


def validate_contract_observation(contract, expected):
    rows = contract.get("per_spec", [])
    if (contract.get("enabled") is not True or contract.get("fail_fast") is not False
            or contract.get("live") is not True or contract.get("ci_safe") is not True
            or contract.get("verified_live") != len(expected)
            or contract.get("gated") != len(expected) or len(rows) != len(expected)
            or len({row.get("spec") for row in rows}) != len(expected)
            or {row.get("spec") for row in rows} != set(expected)
            or type(contract.get("contract_holds")) is not bool):
        raise InventoryError("incomplete or non-exhaustive standing contract")
    for row in rows:
        commands = expected[row["spec"]]
        if row.get("verify_ran") != len(commands):
            raise InventoryError("not every CI-safe requirement ran: " + row["spec"])
        if row.get("conformance") not in {"conformant", "drifted", "broken", "unproven"}:
            raise InventoryError("unqualified contract state")
        details = row.get("verify_details", [])
        if len({d["id"] for d in details}) != len(details):
            raise InventoryError("duplicate requirement outcome")
        if any(d["id"] not in commands or d["cmd"] != commands[d["id"]] for d in details):
            raise InventoryError("unreviewed requirement identity or command")
        if row["conformance"] in {"drifted", "broken"} and not details:
            raise InventoryError("missing requirement failure evidence")
        if row["conformance"] in {"conformant", "unproven"} and details:
            raise InventoryError("contract status hides requirement failures")
        if (row["conformance"] == "unproven") != (len(commands) == 0):
            raise InventoryError("unproven status disagrees with runnable requirements")


def collect_complete_run(source, output, *, timeout=1800):
    """Shared by both profiles: fresh separate trees, full raw suite and gate."""
    source, output = Path(source).resolve(strict=True), Path(output).resolve()
    if output == source or source in output.parents:
        raise InventoryError("evidence directory must be outside reviewed source")
    output.mkdir(parents=True, exist_ok=False)
    suite_source, contract_source = output / 'suite-source', output / 'contract-source'
    files = snapshot_source(source, suite_source)
    if snapshot_source(source, contract_source) != files:
        raise InventoryError("source changed between verification snapshots")
    suite, suite_process = collect_suite(suite_source, output / 'suite', timeout=timeout)
    contract, contract_process = collect_contract(contract_source, output / 'contract', timeout=timeout)
    for root in (source, suite_source, contract_source):
        source_unchanged(root, files)
    evidence = {'suite': suite, 'suite_process': suite_process,
                'contract': contract, 'contract_process': contract_process,
                'source_files': files, 'complete': True,
                'suite_source': str(suite_source), 'contract_source': str(contract_source)}
    write_json(output / 'complete-run.json', evidence)
    return evidence


def qualify_standalone(inventory, evidence):
    """Classify complete reviewed evidence; no Avatar absence can be waived any more."""
    validate_inventory(inventory)
    if evidence.get('complete') is not True:
        raise InventoryError('incomplete profile evidence')
    files = evidence.get('source_files', {})
    if any(files.get(path) != value for group in ('runtime_files', 'source_files')
           for path, value in inventory[group].items()):
        raise InventoryError('evidence is not bound to reviewed source')
    suite, contract = evidence['suite'], evidence['contract']
    dependencies = suite.get('dependencies', {})
    expected_dependencies = {'avatar_contract', 'tree_sitter_java', 'trustchain', 'mcp', 'cryptography'}
    # Standalone is the public-install scenario: no top-level avatar_contract module,
    # so the complete run proves APatch uses only its bundled contract.
    if (set(dependencies) != expected_dependencies or any(type(v) is not bool for v in dependencies.values())
            or dependencies['avatar_contract'] is not False
            or not all(dependencies[name] for name in ('trustchain', 'mcp', 'cryptography'))):
        raise InventoryError('standalone requires no top-level Avatar module and present public verification dependencies')
    outcomes = suite.get('outcomes', {})
    failures = sorted(node for node, row in outcomes.items() if row.get('outcome') == 'failed')
    if failures:
        raise InventoryError('test failures cannot be waived: ' + ', '.join(failures[:5]))
    expected_skips = {row['node']: row for row in inventory['existing_optional_skips']
                      if dependencies[row['dependency']] is False}
    actual_skips = {node: row for node, row in outcomes.items() if row.get('outcome') == 'skipped'}
    if set(actual_skips) != set(expected_skips) or suite.get('collection_skips'):
        raise InventoryError('unexpected or missing optional skip')
    for node in actual_skips:
        message = actual_skips[node].get('message', '')
        if not isinstance(message, str) or 'tree-sitter-java' not in message:
            raise InventoryError('skip does not explain the absent dependency: ' + node)
    unproven = set()
    rows = contract.get('per_spec', [])
    if len({row.get('spec') for row in rows}) != len(rows):
        raise InventoryError('duplicate specification result')
    for row in rows:
        status = row.get('conformance')
        if status not in {'conformant', 'drifted', 'broken', 'unproven'}:
            raise InventoryError('unexpected contract status')
        if status in {'drifted', 'broken'} or row.get('verify_details'):
            raise InventoryError('requirement failures cannot be waived: ' + str(row.get('spec')))
        if status == 'unproven':
            unproven.add(row['spec'])
    if unproven != {row['spec'] for row in inventory['unproven_external_specs']}:
        raise InventoryError('unexpected unproven contract')
    if contract.get('contract_holds') is not True:
        raise InventoryError('missing or red raw standing verdict')
    return {'profile': 'standalone', 'profile_passed': True,
            'raw_suite_passed': True, 'raw_contract_holds': True,
            'external_acceptance': 'not_checked', 'canonical_contract_checked': False,
            'release_authorized': False, 'classified_skips': sorted(expected_skips),
            'unproven_external_specs': sorted(unproven)}


def _git(checkout, *args):
    env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'TMPDIR') if key in os.environ}
    env.update(GIT_NO_REPLACE_OBJECTS='1', GIT_TERMINAL_PROMPT='0')
    proc = subprocess.run(['git', '-C', str(checkout), *args], env=env,
                          capture_output=True, timeout=30)
    if proc.returncode:
        raise InventoryError('canonical peer Git prerequisite failed')
    return proc.stdout


def _toml_version(content):
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib
    return tomllib.loads(content.decode('utf-8'))['project']['version']


def _inverse_vendor_rewrite(content):
    return re.sub(rb'^(\s*)from apatch\._vendor\.avatar_contract(\.| )', rb'\1from avatar_contract\2',
                  content, flags=re.MULTILINE)


def bundled_contract_pin(source):
    """The canonical commit recorded by the vendored contract, read from reviewed bytes."""
    try:
        upstream = json.loads(_read_source(Path(source), VENDORED_UPSTREAM).decode('utf-8'),
                              object_pairs_hook=_unique_json)
    except (UnicodeDecodeError, ValueError) as exc:
        raise InventoryError('malformed bundled Avatar contract record') from exc
    if (not isinstance(upstream, dict) or upstream.get('license') != 'MIT'
            or upstream.get('rewrite', {}).get('from_import') != VENDOR_REWRITE
            or not isinstance(upstream.get('commit'), str)
            or re.fullmatch(r'[0-9a-f]{40}', upstream['commit']) is None
            or not isinstance(upstream.get('files'), dict) or not upstream['files']):
        raise InventoryError('bundled Avatar contract record is incomplete')
    return upstream['commit']


def avatar_prerequisite(source, checkout):
    """Require a clean canonical checkout at the bundled pin whose bytes equal the vendored copy."""
    import io
    import tarfile
    source = Path(source)
    pin = bundled_contract_pin(source)
    if not checkout:
        raise InventoryError('Avatar requires an explicit canonical checkout at the bundled pin')
    upstream = json.loads(_read_source(source, VENDORED_UPSTREAM).decode('utf-8'))
    checkout = Path(checkout).resolve(strict=True)
    if (_git(checkout, 'rev-parse', 'HEAD').decode().strip() != pin
            or Path(_git(checkout, 'rev-parse', '--show-toplevel').decode().strip()).resolve() != checkout
            or _git(checkout, 'status', '--porcelain', '--untracked-files=all').strip()):
        raise InventoryError('canonical Avatar checkout is dirty or at the wrong commit')
    raw = _git(checkout, 'archive', '--format=tar', pin)
    files, package = {}, {}
    version = None
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r:') as archive:
        for member in archive:
            if member.isdir(): continue
            name = _relative_path(member.name).as_posix()
            if not member.isfile():
                raise InventoryError('canonical peer archive contains a substituted/symlinked member')
            content = archive.extractfile(member).read()
            if _read_source(checkout, name) != content:
                raise InventoryError('canonical checkout bytes differ from declared Git object')
            files[name] = sha256(content)
            if name.startswith('avatar_contract/') or name == 'LICENSE': package[name] = files[name]
            if name == 'pyproject.toml': version = _toml_version(content)
    if not version or 'avatar_contract/__init__.py' not in package:
        raise InventoryError('declared peer does not contain the canonical package')
    if upstream.get('files') != package or upstream.get('version') != version:
        raise InventoryError('bundled Avatar contract record differs from the canonical checkout')
    vendored_root = source / VENDORED_CONTRACT
    if not vendored_root.is_dir() or vendored_root.is_symlink():
        raise InventoryError('missing or substituted bundled Avatar contract')
    vendored = {}
    for path in vendored_root.rglob('*'):
        if path.is_symlink():
            raise InventoryError('symlinked bundled Avatar contract member')
        if not path.is_file() or '__pycache__' in path.parts or path.suffix == '.pyc':
            continue
        relative = path.relative_to(vendored_root).as_posix()
        if relative == 'UPSTREAM.json':
            continue
        name = relative if relative == 'LICENSE' else 'avatar_contract/' + relative
        content = _read_source(source, VENDORED_CONTRACT + '/' + relative)
        if name.endswith('.py') and re.search(rb'^\s*(from|import)\s+avatar_contract\b', content, re.MULTILINE):
            raise InventoryError('bundled Avatar contract imports the top-level package: ' + relative)
        vendored[name] = sha256(_inverse_vendor_rewrite(content) if name.endswith('.py') else content)
    if vendored != package:
        raise InventoryError('bundled Avatar contract differs from the canonical checkout')
    return {'pin': pin, 'checkout': str(checkout), 'version': version,
            'source_files': files, 'bundled_files': len(vendored), 'prerequisite_passed': True}


def _copy_checked_files(source, destination, files):
    destination.mkdir(parents=True, exist_ok=False)
    for name, digest in files.items():
        content = _read_source(Path(source), name)
        if sha256(content) != digest:
            raise InventoryError('canonical peer changed before isolated verification')
        path = destination / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod((Path(source) / name).stat().st_mode & 0o777)


def collect_shared_contract(source, output, prerequisite, *, timeout=1800):
    """Private peer copies stay outside the reviewed/public source tree."""
    import shlex
    from apatch.spec import parse_spec_file
    source, output = Path(source).resolve(strict=True), Path(output).resolve()
    if output == source or source in output.parents:
        raise InventoryError('private shared evidence must stay outside reviewed public source')
    output.mkdir(parents=True, exist_ok=False)
    public, peer = output / 'apatch', output / 'avatar-contract'
    public_files = snapshot_source(source, public)
    _copy_checked_files(prerequisite['checkout'], peer, prerequisite['source_files'])
    suite, process = collect_suite(peer, output / 'canonical-suite', timeout=timeout)
    if process['exit_code'] != 0 or suite['collection_skips'] or any(
            row['outcome'] != 'passed' for row in suite['outcomes'].values()):
        raise InventoryError('canonical shared-contract suite failed or skipped checks')
    parsed = parse_spec_file(str(public / 'docs/specs/SPEC-AVATAR-CONTRACT-1.md'))
    checked = []
    # The canonical checks import the canonical package from the verified peer copy;
    # no separately installed avatar-contract is involved.
    shared_env = dict(verification_environment(output), PYTHONPATH=str(peer))
    for requirement in parsed.requirements:
        if not requirement.verify:
            raise InventoryError('shared contract contains an unexecutable requirement')
        result = run_capture(shlex.split(requirement.verify), cwd=public,
            env=shared_env, output=output,
            label='shared-' + requirement.id, timeout=timeout)
        if result['timed_out'] or result['exit_code'] != 0:
            raise InventoryError('canonical shared requirement failed: ' + requirement.id)
        checked.append(requirement.id)
    source_unchanged(public, public_files)
    source_unchanged(peer, prerequisite['source_files'])
    refreshed = avatar_prerequisite(source, prerequisite['checkout'])
    if refreshed != prerequisite:
        raise InventoryError('canonical peer changed during qualification')
    return {'shared_contract_passed': True, 'pin': prerequisite['pin'],
            'requirements': checked, 'canonical_suite': suite}


def qualify_avatar(inventory, evidence, shared):
    validate_inventory(inventory)
    if evidence.get('complete') is not True or shared.get('shared_contract_passed') is not True:
        raise InventoryError('Avatar qualification is missing complete shared-contract evidence')
    suite = evidence['suite']
    deps = suite.get('dependencies', {})
    # APatch uses only its bundled contract: a separately installed top-level
    # avatar_contract may be present or absent, but must be observed.
    if (type(deps.get('avatar_contract')) is not bool
            or not all(deps.get(name) is True for name in ('trustchain', 'mcp', 'cryptography'))
            or type(deps.get('tree_sitter_java')) is not bool):
        raise InventoryError('Avatar profile dependencies were not observed in the actual suite process')
    if (not suite.get('outcomes') or any(row.get('outcome') not in {'passed', 'skipped', 'failed'}
            for row in suite['outcomes'].values())
            or any(evidence.get('source_files', {}).get(path) != digest
                   for group in ('runtime_files', 'source_files') for path, digest in inventory[group].items())):
        raise InventoryError('Avatar evidence is incomplete or not source-bound')
    if (re.fullmatch(r'[0-9a-f]{40}', shared.get('pin', '')) is None
            or not shared.get('requirements') or len(set(shared['requirements'])) != len(shared['requirements'])):
        raise InventoryError('canonical shared-contract evidence is incomplete')
    if suite.get('collection_skips') or any(row.get('outcome') == 'failed' for row in suite['outcomes'].values()):
        raise InventoryError('Avatar integration failures or missing collection coverage cannot be waived')
    skips = {node: row for node, row in suite['outcomes'].items() if row.get('outcome') == 'skipped'}
    expected = {'tests/test_matcher.py::test_evaluate_java_body_match'} if deps.get('tree_sitter_java') is False else set()
    if set(skips) != expected or any('tree-sitter-java' not in row.get('message', '') for row in skips.values()):
        raise InventoryError('Avatar integration skips cannot be waived')
    contract = evidence['contract']
    rows = contract.get('per_spec', [])
    if (not rows or len({row.get('spec') for row in rows}) != len(rows)
            or contract.get('contract_holds') is not True) or any(
            row.get('conformance') != 'conformant' and not (
                row.get('spec') == 'SPEC-AVATAR-CONTRACT-1' and row.get('conformance') == 'unproven')
            for row in rows):
        raise InventoryError('Avatar standing contract is not qualified')
    return {'profile': 'avatar', 'profile_passed': True, 'raw_suite_passed': True,
            'raw_contract_holds': contract['contract_holds'], 'external_acceptance': 'not_checked',
            'release_authorized': False, 'canonical_shared_contract_passed': True,
            'canonical_contract_checked': True,
            'canonical_pin': shared['pin'], 'classified_skips': sorted(skips)}


def validate_contract_policy(source, contract):
    from collections import Counter
    from apatch.conformance import load_conformance_config, resolve_block_on
    config = load_conformance_config(str(source))
    blocking = resolve_block_on(config)
    counts = Counter(row['conformance'] for row in contract['per_spec'])
    holds = not any(counts[name] for name in blocking)
    mode = config.get('mode', 'advisory')
    if (contract.get('mode') != mode or contract.get('block_on') != blocking
            or contract.get('contract_holds') is not holds
            or contract.get('ok') is not (holds or mode != 'blocking')):
        raise InventoryError('raw standing verdict disagrees with the unchanged project policy')
    buckets = contract.get('buckets', {})
    if (not buckets or sum(buckets.values()) != len(contract['per_spec'])
            or any(value != counts[name] for name, value in buckets.items())
            or any(name not in buckets for name in counts)):
        raise InventoryError('raw standing buckets disagree with requirement evidence')


def inspect_installed_runtime():
    """Inspect a fresh isolated interpreter, not an import cached by this runner."""
    code = '''
import hashlib,importlib.util,json,sys
from importlib import metadata
from pathlib import Path
try:
    files={}
    for name in ('apatch','apatch_search_workflows'):
        spec=importlib.util.find_spec(name)
        if spec is None or not spec.origin: raise ValueError('missing runtime: '+name)
        root=Path(spec.origin).parent
        for p in root.rglob('*'):
            if p.is_symlink(): raise ValueError('symlinked installed runtime member')
            if p.is_file() and '__pycache__' not in p.parts and p.suffix!='.pyc':
                files[name+'/'+p.relative_to(root).as_posix()]=hashlib.sha256(p.read_bytes()).hexdigest()
    dependencies={name:importlib.util.find_spec(name) is not None for name in
                  ('avatar_contract','tree_sitter_java','trustchain','mcp','cryptography','pytest','build')}
    versions={name:metadata.version(name) for name in ('apatch','trustchain','mcp','cryptography','pytest','build')}
    print(json.dumps({'ok':True,'files':files,'dependencies':dependencies,'versions':versions,
                      'python':sys.version,'executable':sys.executable}))
except Exception as exc:
    print(json.dumps({'ok':False,'error':str(exc)}))
'''
    process = subprocess.run([sys.executable, '-I', '-c', code],
                             capture_output=True, text=True, timeout=30)
    try:
        result = json.loads(process.stdout)
    except ValueError as exc:
        raise InventoryError('cannot inspect installed qualification runtime') from exc
    if process.returncode or result.get('ok') is not True:
        raise InventoryError('installed qualification runtime or public dependencies are missing')
    return result


def qualification_prerequisite(source, inventory, profile):
    files = public_files(source)
    if files.get('scripts/qualify_oss.py') != sha256(Path(__file__).read_bytes()):
        raise InventoryError('runner differs from reviewed public source')
    verify_inventory_source(inventory, source)
    expected = dict(inventory['runtime_files'])
    # The wheel also contains generated, byte-identical canonical consumer assets.
    setup = ast.parse(_read_source(source, 'setup.py'))
    declarations = [node.value for node in setup.body if isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id == 'CONSUMER_ASSETS'
                            for target in node.targets)]
    if len(declarations) != 1:
        raise InventoryError('missing or ambiguous packaged resource inventory')
    assets = ast.literal_eval(declarations[0])
    if not isinstance(assets, tuple) or not assets or len(set(assets)) != len(assets):
        raise InventoryError('invalid packaged resource inventory')
    for name in assets:
        _relative_path(name)
        if name not in files:
            raise InventoryError('unreviewed packaged consumer resource')
        expected['apatch/_consumer_assets/' + name] = files[name]
    installed = inspect_installed_runtime()
    if (installed.get('files') != expected or installed.get('versions', {}).get('apatch')
            != _toml_version(_read_source(source, 'pyproject.toml'))):
        raise InventoryError('installed APatch is not the reviewed source version and bytes')
    deps = installed.get('dependencies', {})
    if (not all(deps.get(name) is True for name in ('trustchain', 'mcp', 'cryptography', 'pytest', 'build'))
            or type(deps.get('avatar_contract')) is not bool
            or (profile == 'standalone' and deps['avatar_contract'] is not False)):
        raise InventoryError('qualification dependencies do not match the named profile')
    console = Path(sys.executable).parent / 'apatch'
    if (not console.is_file() or console.is_symlink()
            or console.read_text().splitlines()[0] != '#!' + sys.executable):
        raise InventoryError('apatch console is not bound to this qualification interpreter')
    return installed


def run_profile(profile, source, output, *, avatar_checkout=None, timeout=1800):
    """The release entrypoint always collects fresh evidence; it cannot import a PASS."""
    source, output = Path(source).resolve(strict=True), Path(output).resolve()
    if output == source or source in output.parents:
        raise InventoryError('evidence must be outside reviewed public source')
    output.mkdir(parents=True, exist_ok=False)
    report = {'schema': 'apatch.oss-qualification-report.v1', 'profile': profile,
              'run_id': uuid.uuid4().hex, 'started_at': time.time(),
              'profile_passed': False, 'raw_suite_passed': None, 'raw_contract_holds': None,
              'external_acceptance': 'not_checked', 'release_authorized': False,
              'complete': False, 'source': str(source), 'evidence': str(output)}
    try:
        if profile not in {'standalone', 'avatar'}:
            raise InventoryError('unknown qualification profile')
        inventory = load_inventory(source / 'docs/oss-verification-profiles.json')
        before = qualification_prerequisite(source, inventory, profile)
        report['runtime'] = {key: value for key, value in before.items() if key != 'files'}
        peer = avatar_prerequisite(source, avatar_checkout) if profile == 'avatar' else None
        if profile == 'standalone' and avatar_checkout is not None:
            raise InventoryError('standalone must not read a private Avatar checkout')
        evidence = collect_complete_run(source, output / 'complete', timeout=timeout)
        report.update(raw_suite_passed=evidence['suite_process']['exit_code'] == 0,
                      raw_contract_holds=evidence['contract']['contract_holds'])
        if profile == 'avatar':
            shared = collect_shared_contract(source, output / 'shared', peer, timeout=timeout)
            write_json(output / 'shared-contract.json', shared)
            result = qualify_avatar(inventory, evidence, shared)
        else:
            result = qualify_standalone(inventory, evidence)
        if qualification_prerequisite(source, inventory, profile) != before:
            raise InventoryError('qualification runtime changed during execution')
        report.update(result, complete=True,
                      source_manifest_sha256=evidence['source_files']['PUBLIC-SOURCE-MANIFEST.json'])
    except (InventoryError, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        report['error'] = str(exc)
    report['finished_at'] = time.time()
    write_json(output / 'qualification.json', report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('standalone', 'avatar'), required=True)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True,
                        help='New evidence directory outside the public source checkout')
    parser.add_argument('--avatar-checkout', type=Path)
    parser.add_argument('--timeout', type=int, default=1800, help='Seconds per complete run (1..7200)')
    args = parser.parse_args(argv)
    try:
        if not 0 < args.timeout <= 7200:
            raise InventoryError('timeout must be 1..7200 seconds')
        report = run_profile(args.profile, args.source, args.output,
                             avatar_checkout=args.avatar_checkout, timeout=args.timeout)
    except (InventoryError, OSError) as exc:
        print(json.dumps({'profile_passed': False, 'release_authorized': False,
                          'external_acceptance': 'not_checked', 'error': str(exc)}))
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report['profile_passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
