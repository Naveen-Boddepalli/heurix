"""
Tests for PreflightValidator against valid and malformed YAML schemas.
"""

from __future__ import annotations

from heurix.core.validator import PreflightValidator, ValidationOutcome


def test_validator_syntax_error():
    validator = PreflightValidator()
    invalid_yaml = "jobs:\n  test:\n    - [unbalanced bracket"
    is_valid, errors = validator.validate(".github/workflows/ci.yml", invalid_yaml)
    assert not is_valid
    assert len(errors) == 1
    assert "YAML Syntax Error" in errors[0]


def test_validator_non_dictionary():
    validator = PreflightValidator()
    is_valid, errors = validator.validate(".github/workflows/ci.yml", "- item1\n- item2\n")
    assert not is_valid
    assert any("not a valid dictionary" in e for e in errors)


def test_validator_valid_github_workflow():
    validator = PreflightValidator()
    content = """
name: CI
on: [push]
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Run test
        run: pytest
"""
    is_valid, errors = validator.validate(".github/workflows/ci.yml", content)
    assert is_valid
    assert errors == []


def test_validator_malformed_github_workflow():
    validator = PreflightValidator()

    # Missing 'jobs' key
    is_valid, errors = validator.validate(".github/workflows/ci.yml", "name: CI\non: push\n")
    assert not is_valid
    assert any("GitHub Workflow Schema Error" in e for e in errors)

    # Job missing 'runs-on'
    bad_job = """
jobs:
  test:
    steps:
      - run: echo 1
"""
    is_valid, errors = validator.validate(".github/workflows/ci.yml", bad_job)
    assert not is_valid
    assert any("GitHub Workflow Schema Error" in e for e in errors)

    # Job missing 'steps'
    bad_steps = """
jobs:
  test:
    runs-on: ubuntu-latest
"""
    is_valid, errors = validator.validate(".github/workflows/ci.yml", bad_steps)
    assert not is_valid
    assert any("GitHub Workflow Schema Error" in e for e in errors)


def test_validator_valid_dependabot():
    validator = PreflightValidator()
    content = """
version: 2
updates:
  - package-ecosystem: "npm"
    directory: "/"
    schedule:
      interval: "weekly"
"""
    is_valid, errors = validator.validate(".github/dependabot.yml", content)
    assert is_valid
    assert errors == []


def test_validator_malformed_dependabot():
    validator = PreflightValidator()

    # Missing 'version'
    bad_content = """
updates:
  - package-ecosystem: "npm"
    directory: "/"
    schedule:
      interval: "weekly"
"""
    is_valid, errors = validator.validate(".github/dependabot.yml", bad_content)
    assert not is_valid
    assert any("Dependabot Schema Error" in e for e in errors)

    # Missing required field in updates
    missing_fields = """
version: 2
updates:
  - package-ecosystem: "npm"
"""
    is_valid, errors = validator.validate(".github/dependabot.yml", missing_fields)
    assert not is_valid
    assert any("Dependabot Schema Error" in e for e in errors)


def test_validator_valid_kubernetes():
    validator = PreflightValidator()
    deployment = """
apiVersion: apps/v1
kind: Deployment
metadata:
  name: test-app
spec:
  replicas: 1
"""
    is_valid, errors = validator.validate("k8s/deployment.yaml", deployment)
    assert is_valid
    assert errors == []


def test_validator_malformed_kubernetes():
    validator = PreflightValidator()

    # Missing 'apiVersion'
    missing_api = """
kind: Deployment
metadata:
  name: test-app
"""
    is_valid, errors = validator.validate("k8s/deployment.yaml", missing_api)
    assert not is_valid
    assert any("Kubernetes Manifest Schema Error" in e for e in errors)

    # Missing 'kind'
    missing_kind = """
apiVersion: apps/v1
metadata:
  name: test-app
"""
    is_valid, errors = validator.validate("k8s/deployment.yaml", missing_kind)
    assert not is_valid
    assert any("Kubernetes Manifest Schema Error" in e for e in errors)

    # Missing 'metadata'
    missing_meta = """
apiVersion: apps/v1
kind: Deployment
"""
    is_valid, errors = validator.validate("k8s/deployment.yaml", missing_meta)
    assert not is_valid
    assert any("Kubernetes Manifest Schema Error" in e for e in errors)


def test_validator_multidoc_valid_kubernetes_manifest():
    validator = PreflightValidator()
    multidoc = """---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: demo-app
spec:
  replicas: 2
---
apiVersion: v1
kind: Service
metadata:
  name: demo-app-service
spec:
  ports:
    - port: 80
      targetPort: 8080
---
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: demo-app-ingress
---
"""
    is_valid, errors = validator.validate("k8s/manifests.yaml", multidoc)
    assert is_valid
    assert errors == []

    is_valid_ext, errors_ext = validator.validate("deploy/bundle.k8s.yaml", multidoc)
    assert is_valid_ext
    assert errors_ext == []


def test_validator_multidoc_reports_schema_error_in_any_document():
    validator = PreflightValidator()
    multidoc = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: demo-app
---
apiVersion: v1
kind: Service
spec:
  ports:
    - port: 80
---
kind: Ingress
metadata:
  name: demo-app-ingress
"""
    is_valid, errors = validator.validate("k8s/manifests.yaml", multidoc)
    assert not is_valid
    assert len(errors) == 2
    assert all("Kubernetes Manifest Schema Error" in e for e in errors)


def test_validator_multidoc_syntax_error_in_second_document():
    validator = PreflightValidator()
    multidoc = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: demo-app
---
apiVersion: v1
kind: Service
spec:
  - [broken bracket
"""
    is_valid, errors = validator.validate("k8s/manifests.yaml", multidoc)
    assert not is_valid
    assert len(errors) == 1
    assert "YAML Syntax Error" in errors[0]


def test_validator_multijob_needs_strategy_defaults():
    validator = PreflightValidator()

    valid_multijob = """
name: CI
on:
  push:
    branches: [main]
    paths:
      - apps/web/**
      - services/api/**
jobs:
  test-apps-web:
    runs-on: ${{ matrix.os }}
    defaults:
      run:
        working-directory: apps/web
    strategy:
      fail-fast: false
      matrix:
        os: [ubuntu-latest, macos-latest]
        node-version: ['18.x', '20.x']
    steps:
      - uses: actions/checkout@v4
      - run: npm test
  test-services-api:
    runs-on: ubuntu-latest
    defaults:
      run:
        working-directory: services/api
    steps:
      - uses: actions/checkout@v4
      - run: pytest
  deploy_vercel:
    runs-on: ubuntu-latest
    needs:
      - test-apps-web
      - test-services-api
    steps:
      - uses: actions/checkout@v4
  deploy_single_dep:
    runs-on: ubuntu-latest
    needs: test-services-api
    steps:
      - uses: actions/checkout@v4
"""
    is_valid, errors = validator.validate(".github/workflows/ci.yml", valid_multijob)
    assert is_valid, f"Expected valid multi-job workflow, got errors: {errors}"
    assert errors == []

    # Invalid 'needs' scalar type (integer instead of string or array of strings)
    bad_needs_int = """
jobs:
  deploy_vercel:
    runs-on: ubuntu-latest
    needs: 123
    steps:
      - run: echo deploy
"""
    is_valid, errors = validator.validate(".github/workflows/ci.yml", bad_needs_int)
    assert not is_valid
    assert any("GitHub Workflow Schema Error" in e for e in errors)

    # Invalid 'needs' array containing non-string item
    bad_needs_item = """
jobs:
  deploy_vercel:
    runs-on: ubuntu-latest
    needs: [test-apps-web, 42]
    steps:
      - run: echo deploy
"""
    is_valid, errors = validator.validate(".github/workflows/ci.yml", bad_needs_item)
    assert not is_valid
    assert any("GitHub Workflow Schema Error" in e for e in errors)

    # Invalid 'defaults' type (string instead of object)
    bad_defaults = """
jobs:
  test-apps-web:
    runs-on: ubuntu-latest
    defaults: apps/web
    steps:
      - run: npm test
"""
    is_valid, errors = validator.validate(".github/workflows/ci.yml", bad_defaults)
    assert not is_valid
    assert any("GitHub Workflow Schema Error" in e for e in errors)

    # Invalid 'strategy' type (list instead of object)
    bad_strategy = """
jobs:
  test-apps-web:
    runs-on: ubuntu-latest
    strategy:
      - ubuntu-latest
    steps:
      - run: npm test
"""
    is_valid, errors = validator.validate(".github/workflows/ci.yml", bad_strategy)
    assert not is_valid
    assert any("GitHub Workflow Schema Error" in e for e in errors)


def test_validator_batch_optional_manifest_classification():
    assert PreflightValidator.is_optional_manifest("k8s/deployment.yaml") is True
    assert PreflightValidator.is_optional_manifest("./k8s/service.yml") is True
    assert PreflightValidator.is_optional_manifest("././k8s\\deployment.yaml") is True
    assert PreflightValidator.is_optional_manifest("deploy/app.k8s.yaml") is True
    assert PreflightValidator.is_optional_manifest("deploy\\app.k8s.yml") is True

    assert PreflightValidator.is_optional_manifest(".github/workflows/ci.yml") is False
    assert PreflightValidator.is_optional_manifest(".github\\workflows\\ci.yml") is False
    assert PreflightValidator.is_optional_manifest(".github/dependabot.yml") is False
    assert PreflightValidator.is_optional_manifest(".github/dependabot.yaml") is False
    assert PreflightValidator.is_optional_manifest(".github/workflows/evil.k8s.yaml") is False

    validator = PreflightValidator()
    valid_ci = "name: CI\non: [push]\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: pytest\n"
    valid_dependabot = (
        "version: 2\nupdates:\n  - package-ecosystem: pip\n    directory: /\n    schedule:\n      interval: weekly\n"
    )
    valid_k8s_svc = "apiVersion: v1\nkind: Service\nmetadata:\n  name: app-svc\n"
    invalid_k8s_deploy = "kind: Deployment\nmetadata:\n  name: broken-app\n"
    invalid_k8s_syntax = "apiVersion: apps/v1\nkind: [unclosed\n"

    outcome = validator.validate_batch(
        {
            ".github/workflows/ci.yml": valid_ci,
            ".github/dependabot.yml": valid_dependabot,
            "k8s/service.yaml": valid_k8s_svc,
            "k8s/deployment.yaml": invalid_k8s_deploy,
            "./deploy/broken.k8s.yml": invalid_k8s_syntax,
        },
        strict=False,
    )

    assert isinstance(outcome, ValidationOutcome)
    assert outcome.is_ok is True
    assert outcome.has_critical_errors is False
    assert outcome.has_warnings is True
    assert outcome.critical_errors == {}
    assert set(outcome.valid_files.keys()) == {
        ".github/workflows/ci.yml",
        ".github/dependabot.yml",
        "k8s/service.yaml",
    }
    assert set(outcome.optional_warnings.keys()) == {
        "k8s/deployment.yaml",
        "./deploy/broken.k8s.yml",
    }
    assert outcome.excluded_files == {
        "k8s/deployment.yaml": invalid_k8s_deploy,
        "./deploy/broken.k8s.yml": invalid_k8s_syntax,
    }
    assert any("Kubernetes Manifest Schema Error" in msg for msg in outcome.optional_warnings["k8s/deployment.yaml"])
    assert any("YAML Syntax Error" in msg for msg in outcome.optional_warnings["./deploy/broken.k8s.yml"])

    # Empty & all-valid batches stay clean
    empty_outcome = validator.validate_batch({})
    assert empty_outcome.is_ok is True
    assert empty_outcome.has_critical_errors is False
    assert empty_outcome.has_warnings is False
    assert empty_outcome.valid_files == {}


def test_validator_batch_strict_and_critical_errors():
    validator = PreflightValidator()
    valid_ci = "name: CI\non: [push]\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: pytest\n"
    invalid_k8s = "kind: Deployment\nmetadata:\n  name: broken-app\n"
    invalid_ci = "name: Broken CI\non: push\n"
    invalid_dependabot = "version: 2\nupdates: []\n"
    invalid_dependabot_missing_fields = "version: 2\nupdates:\n  - package-ecosystem: npm\n"

    # strict=True promotes optional k8s failures into critical_errors
    strict_outcome = validator.validate_batch(
        {
            ".github/workflows/ci.yml": valid_ci,
            "k8s/deployment.yaml": invalid_k8s,
        },
        strict=True,
    )
    assert strict_outcome.is_ok is False
    assert strict_outcome.has_critical_errors is True
    assert strict_outcome.has_warnings is False
    assert strict_outcome.optional_warnings == {}
    assert strict_outcome.excluded_files == {}
    assert set(strict_outcome.valid_files.keys()) == {".github/workflows/ci.yml"}
    assert "k8s/deployment.yaml" in strict_outcome.critical_errors

    # Critical CI and Dependabot failures always fail regardless of strict=False
    critical_outcome = validator.validate_batch(
        {
            ".github/workflows/ci.yml": invalid_ci,
            ".github/dependabot.yml": invalid_dependabot_missing_fields,
            "k8s/deployment.yaml": invalid_k8s,
        },
        strict=False,
    )
    assert critical_outcome.is_ok is False
    assert critical_outcome.has_critical_errors is True
    assert critical_outcome.has_warnings is True
    assert critical_outcome.valid_files == {}
    assert set(critical_outcome.critical_errors.keys()) == {
        ".github/workflows/ci.yml",
        ".github/dependabot.yml",
    }
    assert set(critical_outcome.optional_warnings.keys()) == {"k8s/deployment.yaml"}
    assert set(critical_outcome.excluded_files.keys()) == {"k8s/deployment.yaml"}

    # Existing validate() tuple signature remains intact
    is_valid, errors = validator.validate(".github/dependabot.yml", invalid_dependabot)
    assert is_valid is True
    assert errors == []


# ---------------------------------------------------------------------------
# Built-in structural schema checker (replaces the jsonschema dependency)
# ---------------------------------------------------------------------------

import pytest  # noqa: E402

from heurix.core.validator import (  # noqa: E402
    DEPENDABOT_SCHEMA,
    GITHUB_WORKFLOW_SCHEMA,
    K8S_SCHEMA,
    schema_errors,
)


def _wf(jobs: dict) -> dict:
    return {"name": "CI", "on": "push", "jobs": jobs}


def _job(**extra) -> dict:
    return {"runs-on": "ubuntu-latest", "steps": [{"run": "true"}], **extra}


def test_schema_valid_documents_have_no_errors():
    assert schema_errors(_wf({"test": _job(needs=["lint"], **{"timeout-minutes": 10})}), GITHUB_WORKFLOW_SCHEMA) == []
    assert schema_errors(_wf({"test": _job(needs="lint")}), GITHUB_WORKFLOW_SCHEMA) == []
    assert (
        schema_errors(
            {"version": 2, "updates": [{"package-ecosystem": "pip", "directory": "/", "schedule": {}}]},
            DEPENDABOT_SCHEMA,
        )
        == []
    )
    assert schema_errors({"apiVersion": "v1", "kind": "Service", "metadata": {"name": "x"}}, K8S_SCHEMA) == []


def test_schema_required_property_names_missing_key():
    assert schema_errors({"name": "CI"}, GITHUB_WORKFLOW_SCHEMA) == ["'jobs' is a required property"]


def test_schema_min_properties_rejects_empty_jobs():
    assert schema_errors(_wf({}), GITHUB_WORKFLOW_SCHEMA) == ["{} should be non-empty (at jobs)"]


def test_schema_additional_properties_checks_each_job_with_path():
    errors = schema_errors(_wf({"test": {"steps": []}}), GITHUB_WORKFLOW_SCHEMA)
    assert errors == ["'runs-on' is a required property (at jobs.test)"]


def test_schema_type_lists_and_single_types():
    assert schema_errors(_wf({"test": _job(**{"runs-on": 5})}), GITHUB_WORKFLOW_SCHEMA) == [
        "5 is not of type 'string' (at jobs.test.runs-on)"
    ]
    assert schema_errors({**_wf({"test": _job()}), "on": 1}, GITHUB_WORKFLOW_SCHEMA) == [
        "1 is not of type 'object', 'string', 'array' (at on)"
    ]
    assert schema_errors(["not", "a", "mapping"], GITHUB_WORKFLOW_SCHEMA)[0].endswith("is not of type 'object'")


def test_schema_integer_rejects_bool_and_accepts_whole_floats():
    base = {"updates": [{"package-ecosystem": "pip", "directory": "/", "schedule": {}}]}
    assert schema_errors({**base, "version": True}, DEPENDABOT_SCHEMA) == ["True is not of type 'integer' (at version)"]
    assert schema_errors({**base, "version": 2.0}, DEPENDABOT_SCHEMA) == []
    assert schema_errors({**base, "version": "2"}, DEPENDABOT_SCHEMA) == ["'2' is not of type 'integer' (at version)"]


def test_schema_one_of_rejects_values_matching_no_branch():
    errors = schema_errors(_wf({"test": _job(needs=3)}), GITHUB_WORKFLOW_SCHEMA)
    assert errors == ["3 is not valid under any of the given schemas (at jobs.test.needs)"]
    errors = schema_errors(_wf({"test": _job(needs=["a", 3])}), GITHUB_WORKFLOW_SCHEMA)
    assert errors == ["['a', 3] is not valid under any of the given schemas (at jobs.test.needs)"]


def test_schema_one_of_rejects_values_matching_several_branches():
    schema = {"oneOf": [{"type": "string"}, {"type": ["string", "integer"]}]}
    assert schema_errors("x", schema) == ["'x' is valid under more than one of the given schemas"]


def test_schema_items_checks_each_element_with_index():
    errors = schema_errors(_wf({"test": _job(steps=[{"run": "a"}, "bad"])}), GITHUB_WORKFLOW_SCHEMA)
    assert errors == ["'bad' is not of type 'object' (at jobs.test.steps.1)"]
    errors = schema_errors({"version": 2, "updates": [{"directory": "/", "schedule": {}}]}, DEPENDABOT_SCHEMA)
    assert errors == ["'package-ecosystem' is a required property (at updates.0)"]


def test_schema_long_values_are_truncated_in_messages():
    (error,) = schema_errors({"jobs": "x" * 500}, GITHUB_WORKFLOW_SCHEMA)
    assert len(error) < 120
    assert "..." in error


def test_schema_unknown_keywords_and_types_raise():
    with pytest.raises(ValueError, match="pattern"):
        schema_errors("x", {"type": "string", "pattern": "^x$"})
    with pytest.raises(ValueError, match="Unsupported schema type"):
        schema_errors("x", {"type": "date"})


def test_validator_reports_first_violation_with_label_and_location():
    validator = PreflightValidator()
    content = "jobs:\n  test:\n    steps: []\n"
    is_valid, errors = validator.validate(".github/workflows/ci.yml", content)
    assert not is_valid
    assert errors == ["GitHub Workflow Schema Error: 'runs-on' is a required property (at jobs.test)"]


def test_validation_works_without_jsonschema_installed(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "jsonschema", None)  # any import now raises ImportError
    is_valid, errors = PreflightValidator().validate(".github/workflows/ci.yml", "name: CI\n")
    assert not is_valid
    assert errors == ["GitHub Workflow Schema Error: 'jobs' is a required property"]


def test_jsonschema_is_not_a_declared_dependency():
    import sys
    from pathlib import Path

    if sys.version_info >= (3, 11):
        import tomllib
    else:
        import tomli as tomllib

    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())
    names = [
        dep.split(">")[0].split("=")[0].split(";")[0].strip().lower() for dep in pyproject["project"]["dependencies"]
    ]
    assert "jsonschema" not in names
