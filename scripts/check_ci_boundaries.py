"""Reject accidental privileged build work in the restricted CI test pool."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEST_RUNNER = "${{ vars.PALIMPSEST_CI_RUNNER || 'ubuntu-24.04' }}"
BUILD_RUNNER = "ubuntu-latest"
RELEASE_CALLS = {
    'acceptance': '    uses: ./.github/workflows/pull-request.yml',
    'browser-suite': '    uses: ./.github/workflows/local-ui.yml\n    permissions:\n      contents: read\n      actions: read\n      attestations: read',
    'native-suite': '    uses: ./.github/workflows/hermes-native.yml',
}


def routing_errors(name, text):
    """Check the repository's explicit, literal job routing convention.

    This is a configuration regression guard, not a YAML security validator or
    a replacement for Kubernetes pod admission and runner credential isolation.
    """
    errors = []
    if "jobs:\n" not in text:
        return [f"{name}: missing jobs"]
    body = text.split("jobs:\n", 1)[1]
    jobs = list(re.finditer(r"^  ([A-Za-z0-9_-]+):\s*$", body, re.MULTILINE))
    if not jobs:
        return [f"{name}: no explicit jobs"]
    for index, match in enumerate(jobs):
        block = body[match.end():jobs[index + 1].start() if index + 1 < len(jobs) else len(body)]
        runners = re.findall(r"^    runs-on:\s*([^\n]+)$", block, re.MULTILINE)
        label = f"{name}/{match.group(1)}"
        # Only literal local reusable workflows at the same revision. Each
        # referenced file is independently checked for its own runner boundaries.
        if name == "release-gates.yml" and match.group(1) in RELEASE_CALLS:
            if block.strip() != RELEASE_CALLS[match.group(1)].strip():
                errors.append(f"{label}: unexpected release workflow call")
            continue
        if len(runners) != 1:
            errors.append(f"{label}: require one explicit runner")
            continue
        runner = runners[0].strip().strip("\"'")
        # The rootless apt artifact producer is pinned to Ubuntu 24.04 because
        # the consumer's extracted runtime is explicitly built for Noble.
        noble_artifact_builder = name == "browser-runtime.yml" and match.group(1) == "build" and runner == "ubuntu-24.04"
        windows_smoke = (name, match.group(1), runner) == ('windows-installer.yml', 'smoke', 'windows-2025')
        if runner not in {TEST_RUNNER, BUILD_RUNNER} and not noble_artifact_builder and not windows_smoke:
            errors.append(f"{label}: unknown or dynamic runner")
        if runner == TEST_RUNNER:
            if re.search(
                r"\b(?:docker|podman|sudo)\b|privileged\s*:|/var/run/[^\s]*\.sock|^    (?:container|services):",
                block, re.IGNORECASE | re.MULTILINE,
            ):
                errors.append(f"{label}: build/runtime privilege requested in restricted runner pool")
        if name == "release-gates.yml" and runner != BUILD_RUNNER:
            errors.append(f"{label}: tagged release requires separate compatible build runner")
    return errors


def main():
    errors = []
    for path in sorted([*(ROOT / ".github/workflows").glob("*.yml"),
                        *(ROOT / ".github/workflows").glob("*.yaml")]):
        errors.extend(routing_errors(path.name, path.read_text()))
    if errors:
        raise SystemExit("\n".join(errors))
    print("CI boundaries: restricted test pool and separate hosted build runner verified")


if __name__ == "__main__":
    main()
