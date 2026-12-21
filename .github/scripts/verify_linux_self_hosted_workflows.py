from __future__ import annotations

import argparse
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TRUSTED_CANDIDATE_ENTRYPOINT = "run_all"


class LinuxRunnerPolicyError(RuntimeError):
    pass


def fail(message: str) -> None:
    raise LinuxRunnerPolicyError(message)


def _job_blocks(body: str) -> list[tuple[str, str]]:
    lines = body.replace("\r\n", "\n").splitlines()
    jobs = [i for i, line in enumerate(lines) if re.match(r"^jobs\s*:\s*(?:#.*)?$", line)]
    if len(jobs) != 1:
        fail(f"workflow must contain exactly one top-level jobs mapping; got {len(jobs)}")
    start = jobs[0] + 1
    end = len(lines)
    for i in range(start, len(lines)):
        if lines[i].strip() and not lines[i][0].isspace() and not lines[i].lstrip().startswith("#"):
            end = i
            break
    headers: list[tuple[int, str]] = []
    for i in range(start, end):
        match = re.match(r"^  ([A-Za-z_][A-Za-z0-9_.-]*)\s*:\s*(?:#.*)?$", lines[i])
        if match:
            headers.append((i, match.group(1)))
    if not headers:
        fail("workflow jobs mapping is empty")
    result: list[tuple[str, str]] = []
    for pos, (index, job_id) in enumerate(headers):
        stop = headers[pos + 1][0] if pos + 1 < len(headers) else end
        result.append((job_id, "\n".join(lines[index:stop])))
    return result


def _labels(job: str) -> tuple[str, ...] | None:
    matches = re.findall(r"(?m)^    runs-on:\s*([^#\n]+?)\s*(?:#.*)?$", job)
    if len(matches) != 1:
        return None
    raw = matches[0].strip()
    if not raw or "${{" in raw or "$(" in raw or "`" in raw:
        return None
    if raw.startswith("["):
        if not raw.endswith("]"):
            return None
        parts = [part.strip() for part in raw[1:-1].split(",")]
    else:
        if any(ch in raw for ch in "{}[]"):
            return None
        parts = [raw]
    labels = tuple(part.strip("'\"") for part in parts if part)
    if not labels or any(not re.fullmatch(r"[A-Za-z0-9_.-]+", label) for label in labels):
        return None
    return labels


def _has_label(labels: tuple[str, ...], wanted: str) -> bool:
    return any(label.lower() == wanted for label in labels)


def inspect_workflow(relative: str, body: str) -> list[str]:
    findings: list[str] = []
    for job_id, job in _job_blocks(body):
        where = f"{relative}:{job_id}"
        uses = re.findall(r"(?m)^    uses:\s*([^#\n]+)", job)
        if uses:
            if len(uses) != 1 or re.search(r"(?m)^    runs-on:", job):
                findings.append(f"{where}: reusable-workflow job has invalid uses/runs-on combination")
            continue
        labels = _labels(job)
        if labels is None:
            findings.append(f"{where}: runs-on must be one literal label selector")
            continue
        lowered = tuple(label.lower() for label in labels)
        if lowered[0] != "self-hosted":
            findings.append(f"{where}: first runner label must be self-hosted")
        if "linux" not in lowered:
            findings.append(f"{where}: active repository job must include the linux self-hosted capability label")
        if "windows" in lowered or "macos" in lowered:
            findings.append(f"{where}: active repository job must select Linux rather than another self-hosted OS capability")
        for label in labels:
            if label.lower().startswith(("ubuntu-", "windows-", "macos-")):
                findings.append(f"{where}: GitHub-hosted runner label is forbidden: {label}")
        for shell in re.findall(r"(?m)^\s{8}shell:\s*([^#\n]+?)\s*(?:#.*)?$", job):
            value = shell.strip().strip("'\"").lower()
            if value != "bash":
                findings.append(f"{where}: explicit run shell must be bash on the Linux CI surface: {value}")
    return findings


def collect(root: Path) -> list[str]:
    directory = root / ".github" / "workflows"
    paths = sorted(directory.glob("*.yml")) + sorted(directory.glob("*.yaml"))
    if not paths:
        return ["no GitHub Actions workflows found"]
    findings: list[str] = []
    for path in paths:
        if not path.is_file() or path.is_symlink():
            findings.append(f"{path.relative_to(root).as_posix()}: workflow must be a regular file")
            continue
        body = path.read_text(encoding="utf-8")
        findings.extend(inspect_workflow(path.relative_to(root).as_posix(), body))
    return sorted(set(findings))


def run_all(root: Path) -> None:
    findings = collect(root)
    if findings:
        fail("Linux self-hosted workflow policy failed:\n- " + "\n- ".join(findings))


def _expect_failure(body: str, token: str, identity: str) -> None:
    findings = inspect_workflow(".github/workflows/demo.yml", body)
    if not any(token in finding for finding in findings):
        raise AssertionError(f"{identity}: planted Linux-runner defect was not rejected: {token}; findings={findings}")


def selftest() -> None:
    positive = """jobs:
  verify:
    runs-on: [self-hosted, linux, poiseke-backtest]  # runner-aware comment
    steps:
      - name: verify
        shell: bash
        run: python verify.py
# Windows self-hosted runners may exist outside active repository job selection.
"""
    findings = inspect_workflow(".github/workflows/demo.yml", positive)
    assert not findings, f"LINUX-RUNNER-POSITIVE-001: {findings}"

    _expect_failure(positive.replace("[self-hosted, linux, poiseke-backtest]", "[self-hosted, poiseke-backtest]", 1), "must include the linux", "LINUX-RUNNER-NEG-001")
    _expect_failure(positive.replace("[self-hosted, linux, poiseke-backtest]", "[self-hosted, windows]", 1), "must include the linux", "LINUX-RUNNER-NEG-002")
    _expect_failure(positive.replace("[self-hosted, linux, poiseke-backtest]", "ubuntu-latest", 1), "first runner label", "LINUX-RUNNER-NEG-003")
    _expect_failure(positive.replace("[self-hosted, linux, poiseke-backtest]", "${{ matrix.runner }}", 1), "literal label selector", "LINUX-RUNNER-NEG-004")
    _expect_failure(positive.replace("shell: bash", "shell: powershell", 1), "explicit run shell must be bash", "LINUX-RUNNER-NEG-005")
    _expect_failure(positive.replace("    runs-on: [self-hosted, linux, poiseke-backtest]  # runner-aware comment", "    runs-on:\n      - self-hosted\n      - linux", 1), "literal label selector", "LINUX-RUNNER-NEG-006")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    try:
        if args.selftest:
            selftest()
        else:
            run_all(args.root.resolve())
    except (LinuxRunnerPolicyError, AssertionError) as exc:
        print(f"FAIL: {exc}")
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
