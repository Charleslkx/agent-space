"""Inspect tracked files only. No project imports or executable metadata in discovery."""

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import tomllib
from pathlib import Path

POLICY = json.loads(Path(__file__).with_name("policy.json").read_text())
SUPPORTED = {"python", "skill", "mcp", "shell", "node", "vscode", "shared", "container"}
SOURCE = {
    ".py",
    ".sh",
    ".js",
    ".ts",
    ".rs",
    ".go",
    ".java",
    ".tsx",
    ".c",
    ".cpp",
    ".rb",
    ".kt",
    ".swift",
    ".cs",
    ".php",
}


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def tracked(root):
    raw = subprocess.check_output(["git", "ls-files", "-z", "--stage"], cwd=root)
    files = {}
    for row in raw.decode().split("\0"):
        if not row:
            continue
        meta, name = row.split("\t", 1)
        path = Path(name)
        if name in (".github/quality.py", ".github/policy.json"):
            continue
        if set(path.parts).intersection(POLICY["ignore"]):
            continue
        if not meta.startswith("100") or (root / path).is_symlink():
            continue
        files[path] = meta.split()[1]
    return files


def discover(root, files):
    groups = {}
    for path in files:
        kind = POLICY["markers"].get(path.name)
        if kind:
            groups.setdefault(path.parent, set()).add(kind)
    # Common scripts and tests share their parent's project when no manifest exists.
    owners = {}
    for path in files:
        base = next((d for d in path.parents if d in groups), None)
        if base is None and (
            path.suffix in SOURCE
            or path.suffix.lower()
            not in (
                "",
                ".md",
                ".txt",
                ".json",
                ".toml",
                ".yml",
                ".yaml",
                ".png",
                ".jpg",
                ".gif",
                ".svg",
                ".ico",
                ".pdf",
                ".lock",
                ".html",
                ".css",
            )
        ):
            base = next(
                (d.parent for d in path.parents if d.name in ("scripts", "tests")),
                path.parent,
            )
            kind = (
                "shared"
                if (base / "tests") in path.parents
                or (base / "scripts") in path.parents
                else "unknown"
            )
            owners.setdefault(base, set()).add(kind)
    groups.update(owners)
    items = []
    for base, kinds in sorted(groups.items()):
        local = [
            p.relative_to(base)
            for p in files
            if next((d for d in p.parents if d in groups), None) == base
        ]
        names = sorted(map(str, local))
        errors = []
        name = version = ""
        for filename in (
            "pyproject.toml",
            "package.json",
            "SKILL.md",
            "requirements.txt",
        ):
            if filename not in names:
                continue
            try:
                text = (root / base / filename).read_text()
                if filename == "pyproject.toml":
                    data = tomllib.loads(text).get("project", {})
                    name = data.get("name", "")
                    version = data.get("requires-python", "")
                if filename == "package.json":
                    data = json.loads(text)
                    name = data.get("name", "")
                    if "vscode" in data.get("engines", {}):
                        kinds.add("vscode")
                if filename == "SKILL.md":
                    match = re.search(r"(?m)^name:\s*(.+)$", text)
                    if not match or not text.startswith("---"):
                        errors.append(filename)
                    else:
                        name = match[1]
                if re.search(r"(?i)\b(?:fastmcp|mcp|@modelcontextprotocol)\b", text):
                    kinds.add("mcp")
            except (ValueError, TypeError, AttributeError):
                errors.append(filename)
        if any(p.suffix == ".sh" for p in local):
            kinds.add("shell")
        tests = [s for s in names if re.fullmatch(r"(.*/)?test_[^/]+\.(py|sh)", s)]
        managers = [
            s
            for s in names
            if s
            in (
                "uv.lock",
                "poetry.lock",
                "requirements.txt",
                "package-lock.json",
                "yarn.lock",
                "pnpm-lock.yaml",
            )
        ]
        frameworks = sorted(
            {
                f
                for s in tests
                if s.endswith(".py")
                for f in ("pytest", "unittest")
                if f in (root / base / s).read_text(errors="replace")
            }
        )
        standalone = [
            s
            for s in tests
            if s.endswith(".py")
            and not re.search(
                r"(?m)^\s*(?:import|from)\s+(?:unittest|pytest)\b",
                (root / base / s).read_text(errors="replace"),
            )
        ]
        status = "Pending"
        if str(base) in POLICY["excluded"]:
            status = "Excluded"
        elif kinds - SUPPORTED:
            status = "Unsupported"
        elif (
            (
                any(
                    t.endswith(".py")
                    and "__main__" not in (root / base / t).read_text(errors="replace")
                    for t in standalone
                )
            )
            or not tests
            or "node" in kinds
            or "pytest" in frameworks
            or ("python" in kinds and "uv.lock" not in managers)
        ):
            status = "Partial"
        items.append(
            {
                "path": str(base),
                "types": sorted(kinds),
                "name": str(name),
                "requires": str(version),
                "managers": managers,
                "frameworks": frameworks,
                "standalone": standalone,
                "tests": tests,
                "errors": errors,
                "files": names,
                "status": status,
                "identity": digest(
                    str(name) or str(sorted(files[base / p] for p in local))
                ),
            }
        )
    return items


def run(root, item):
    started = time.monotonic()
    base = root / item["path"]
    count = 0

    def command(*args, cwd=base, env=None):
        proc = subprocess.run(
            args,
            check=False,
            env=env,
            cwd=cwd,
            timeout=300,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        if proc.returncode:
            raise RuntimeError(Path(args[0]).name)
        return proc.stdout.decode(errors="replace")

    status = item["status"]
    reason = ""
    try:
        if status != "Excluded":
            if item["errors"]:
                raise RuntimeError("manifest")
            for name in item["files"]:
                path = base / name
                if path.name == "Dockerfile" and not re.search(
                    r"(?im)^FROM\s+", path.read_text()
                ):
                    raise RuntimeError("Dockerfile")
                if path.suffix == ".py":
                    compile(path.read_bytes(), name, "exec")
                if path.suffix == ".sh":
                    command("bash", "-n", str(path))
                if path.suffix in (".js", ".mjs", ".cjs"):
                    command("node", "--check", str(path))
            if item["tests"] and status in ("Pending", "Partial"):
                python = sys.executable
                if "uv.lock" in item["managers"]:
                    command("uv", "sync", "--locked", "--python", "3.12")
                    python = str(base / ".venv/bin/python")
                if (
                    "shared" in item["types"]
                    and "tests/test_installation.py" in item["tests"]
                    and any(base.glob("*/requirements-setup.txt"))
                ):
                    command(
                        "uv", "venv", "--allow-existing", "--python", "3.12", ".venv"
                    )
                    python = str(base / ".venv/bin/python")
                    command("uv", "pip", "install", "--python", python, "lark-oapi")
                if (
                    "mcp" in item["types"]
                    and base != root
                    and (base.parent / "tests/test_oauth_clients.py").is_file()
                ):
                    contract = base.parent / "tests/test_oauth_clients.py"
                    if base.name in contract.read_text():
                        output = command(
                            python,
                            "-m",
                            "unittest",
                            "discover",
                            "-s",
                            "tests",
                            "-p",
                            contract.name,
                            cwd=base.parent,
                            env={**os.environ, "MCP_SERVICE": base.name},
                        )
                        total = re.search(r"Ran (\d+) tests?", output)
                        if not total or not int(total[1]) or "skipped=" in output:
                            status = "Partial"
                        else:
                            count += int(total[1])
                    else:
                        status = "Partial"
                for script in item["standalone"]:
                    if "__main__" not in (base / script).read_text(errors="replace"):
                        continue
                    command(python, str(base / script))
                    count += 1
                for script in item["tests"]:
                    if not script.endswith(".py") or script in item["standalone"]:
                        continue
                    if "pytest" in (base / script).read_text(errors="replace"):
                        continue
                    test = Path(script)
                    out = command(
                        python,
                        "-m",
                        "unittest",
                        "discover",
                        "-s",
                        str(test.parent),
                        "-p",
                        test.name,
                    )
                    matches = re.findall(r"Ran (\d+) tests?", out)
                    if not matches or not int(matches[-1]) or "skipped=" in out:
                        status = "Partial"
                    if matches:
                        count += int(matches[-1])
                for name in item["tests"]:
                    if name.endswith(".sh"):
                        command("bash", str(base / name))
                        count += 1
                if status == "Pending":
                    status = "Covered" if count else "Partial"
    except (
        SyntaxError,
        OSError,
        subprocess.TimeoutExpired,
        RuntimeError,
        ValueError,
    ) as exc:
        status = "Failed"
        reason = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
    return {
        "status": status,
        "count": count,
        "reason": reason,
        "seconds": round(time.monotonic() - started, 1),
    }


if __name__ == "__main__":
    root = Path(sys.argv[1]).resolve()
    projects = discover(root, tracked(root))
    if len(sys.argv) == 2:
        print(json.dumps(list(range(len(projects))) or [-1]))
    else:
        index = int(sys.argv[2])
        if index < 0:
            raise SystemExit("No projects discovered")
        result = run(root, projects[index])
        Path(f"result-{index}.json").write_text(json.dumps(result))
        print(projects[index]["path"].encode("unicode_escape").decode(), result)
        sys.exit(result["status"] == "Failed")
