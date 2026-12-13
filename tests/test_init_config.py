from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from dagster_uc.config import load_config
from dagster_uc.manage_user_code_deployments import app

runner = CliRunner()


@pytest.mark.parametrize(
    ("project_name_override_input", "expected_override"),
    [
        ("my-custom-project", "my-custom-project"),
        ("", ""),
    ],
)
def test_init_config_generates_loadable_yaml(
    tmp_path: Path,
    project_name_override_input: str,
    expected_override: str,
) -> None:
    """Verify init-config writes a valid nested YAML config that load_config can load."""
    config_file = tmp_path / ".config_user_code_deployments.yaml"

    prompts = [
        "dev",  # environment
        "example/repo.py",  # code_path
        ".",  # repository_root
        "1.11.16",  # dagster_version
        "n",  # cicd
        "http://dagster.dev",  # dagster_gui_url
        "y",  # use_latest_chart_version
        "y",  # use_project_name
        project_name_override_input,  # project_name_override
        ".",  # docker_root
        "docker/dev.Dockerfile",  # dockerfile
        "example",  # image_prefix
        "dagster-uc.dev.acr.io",  # container_registry
        "helm/dagster/dagster-user-deployments",  # container_registry_chart_path
        "y",  # use_az_login
        "aks-dev",  # context
        "dagster",  # namespace
        "cpunode",  # node
        '{"cpu": "150m", "memory": "750Mi"}',  # requests
        '{"cpu": "4000m", "memory": "2000Mi"}',  # limits
        "dagster-user-deployments-values-yaml",  # deployments_configmap_name
        "dagster-workspace-yaml",  # workspace_yaml_configmap_name
    ]

    result = runner.invoke(
        app,
        ["init-config", "--file", str(config_file)],
        input="\n".join(prompts) + "\n",
    )

    assert result.exit_code == 0, result.output
    assert config_file.exists()

    raw = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert "dev" in raw
    dev_section = raw["dev"]
    assert isinstance(dev_section["project_name_override"], str)
    assert dev_section["project_name_override"] == expected_override
    assert "docker" in dev_section
    assert "helm" in dev_section
    assert "kubernetes" in dev_section
    assert "chart" in dev_section

    loaded = load_config("dev", path=str(config_file))
    assert loaded.environment == "dev"
    assert loaded.code_path == "example/repo.py"
    assert loaded.dagster_version == "1.11.16"
    assert loaded.project_name_override == expected_override
    assert loaded.docker_config.container_registry == "dagster-uc.dev.acr.io"
    assert loaded.docker_config.dockerfile == "docker/dev.Dockerfile"
    assert loaded.kubernetes_config.context == "aks-dev"
    assert loaded.kubernetes_config.namespace == "dagster"
    assert loaded.kubernetes_config.node == "cpunode"
    assert loaded.kubernetes_config.requests is not None
    assert loaded.kubernetes_config.requests.cpu == "150m"
    assert loaded.kubernetes_config.limits is not None
    assert loaded.kubernetes_config.limits.memory == "2000Mi"
    assert (
        loaded.dagster_chart_config.deployments_configmap_name
        == "dagster-user-deployments-values-yaml"
    )
