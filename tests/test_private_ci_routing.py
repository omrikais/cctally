"""A failed suite's artifact carries only the validated, scrubbed extract."""
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


@pytest.mark.parametrize("workflow", ["ci.yml", "ci-linux-matrix.yml", "release-candidate.yml", "nightly.yml"])
def test_a_failed_suite_uploads_only_its_validated_scrubbed_extract(workflow):
    """Detects a workflow publishing raw test output, which names private
    paths, or uploading the scrubbed extract without the validator's check."""
    if not (WORKFLOWS / workflow).exists():
        pytest.skip("mirror-private workflow")
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    assert "CCTALLY_TEST_ALL_EXPORT_DIR" in text
    seen = 0
    for job in yaml.safe_load(text)["jobs"].values():
        steps = job.get("steps") or []
        for index, step in enumerate(steps):
            if not str((step.get("with") or {}).get("name", "")).startswith("failure-context-"):
                continue
            seen += 1
            paths = step["with"]["path"].split("\n")
            files = [path.rsplit("/", 1) for path in paths if path]
            assert [name for _, name in files] == ["failure-context.txt", "outcome.json"], paths
            assert len({directory for directory, _ in files}) == 1, paths
            check = steps[index - 1]
            assert check["env"]["CCTALLY_EXTRACT"] == paths[0] and "path.unlink()" in check["run"]
            assert "validate_export" in check["run"]
            assert step["if"] == "failure() || cancelled()"
    assert seen == 1, workflow
    assert ".log" not in text.split("path: |", 1)[1], "a raw log is uploaded"
