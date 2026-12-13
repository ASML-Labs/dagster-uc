from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import yaml

from dagster_uc._helm.models import ReleaseRevisionStatus
from dagster_uc.config import HookScript, load_config
from dagster_uc.manage_user_code_deployments import build_push_container
from dagster_uc.uc_handler import DagsterUserCodeHandler
from dagster_uc.utils import build_and_push, gen_tag


def test_gen_new_deployment_yaml_uses_posix_separators() -> None:
    """Verify image repository and in-container code path always use forward slashes."""
    config = load_config("dev", path="tests/config/.config_user_code_deployments.yaml")
    handler = DagsterUserCodeHandler(config, MagicMock())

    with_prefix = handler.gen_new_deployment_yaml(
        name="my-proj--feat",
        image_prefix="example",
        tag="1.11.16-0",
    )
    assert with_prefix["image"]["repository"] == "dagster-uc.dev.acr.io/example/my-proj--feat"
    assert with_prefix["dagsterApiGrpcArgs"] == ["-f", "./example/repo.py"]
    assert "\\" not in with_prefix["image"]["repository"]
    assert "\\" not in with_prefix["dagsterApiGrpcArgs"][1]

    without_prefix = handler.gen_new_deployment_yaml(
        name="my-proj--feat",
        image_prefix="",
        tag="1.11.16-0",
    )
    assert without_prefix["image"]["repository"] == "dagster-uc.dev.acr.io/my-proj--feat"
    assert "\\" not in without_prefix["image"]["repository"]


def test_deploy_to_k8s_oci_chart_ref_uses_posix_separators() -> None:
    """Verify OCI chart_ref passed to Helm always uses forward slashes."""
    config = load_config("dev", path="tests/config/.config_user_code_deployments.yaml")
    handler = DagsterUserCodeHandler(config, MagicMock())

    mock_configmap = {"data": {"yaml": yaml.dump({"deployments": []})}}
    mock_installed = MagicMock()
    mock_installed.status = ReleaseRevisionStatus.DEPLOYED

    mock_helm_client = MagicMock()
    mock_helm_client.get_chart = AsyncMock(return_value=MagicMock())
    mock_helm_client.install_or_upgrade_release = AsyncMock(return_value=mock_installed)

    with (
        patch.object(handler, "_read_namespaced_config_map", return_value=mock_configmap),
        patch.object(handler, "update_dagster_workspace_yaml"),
        patch("dagster_uc.uc_handler.login_registry_helm"),
        patch("dagster_uc._helm.Client", return_value=mock_helm_client),
    ):
        handler.deploy_to_k8s(reload_dagster=False)

    mock_helm_client.get_chart.assert_awaited_once_with(
        chart_ref="oci://dagster-uc.dev.acr.io/helm/dagster/dagster-user-deployments",
        version=None,
    )


def test_gen_tag_uses_posix_separators() -> None:
    """Verify podman search image reference uses forward slashes."""
    completed = subprocess.CompletedProcess(
        args="podman search",
        returncode=0,
        stdout=b"1.11.16-0\n1.11.16-1\n",
        stderr=b"",
    )
    with patch("dagster_uc.utils.run_cli_command", return_value=completed) as mock_run:
        tag = gen_tag(
            deployment_name="example/my-proj--feat",
            container_registry="dagster-uc.dev.acr.io",
            dagster_version="1.11.16",
            use_az_login=False,
        )

    assert tag == "1.11.16-2"
    cmd = mock_run.call_args.args[0]
    assert "dagster-uc.dev.acr.io/example/my-proj--feat" in cmd
    assert "\\" not in cmd


def test_build_and_push_uses_posix_image_refs(tmp_path: Path) -> None:
    """Verify podman build -t and podman push image references use forward slashes."""
    completed = subprocess.CompletedProcess(args=[], returncode=0, stdout=b"", stderr=b"")
    with patch("dagster_uc.utils.subprocess.run", return_value=completed) as mock_run:
        build_and_push(
            repository_root=str(tmp_path),
            image_registry="dagster-uc.dev.acr.io",
            image_name="example/my-proj--feat",
            dockerfile="Dockerfile",
            use_sudo=False,
            tag="1.11.16-0",
            branch_name="feat",
            use_az_login=False,
            build_envs=[],
            build_args=[],
        )

    assert mock_run.call_count == 2
    build_cmd = mock_run.call_args_list[0].args[0]
    push_cmd = mock_run.call_args_list[1].args[0]
    expected_ref = "dagster-uc.dev.acr.io/example/my-proj--feat:1.11.16-0"
    assert build_cmd[build_cmd.index("-t") + 1] == expected_ref
    assert push_cmd[-1] == expected_ref


def test_build_push_container_uses_posix_image_name() -> None:
    """Verify build_push_container passes forward-slash image_name to build_and_push and hooks."""
    config = load_config("dev", path="tests/config/.config_user_code_deployments.yaml")
    config.hooks.pre_deployment = [HookScript(script="check.py", args=["{{ full_image }}"])]

    with (
        patch("dagster_uc.manage_user_code_deployments.handler", create=True) as mock_handler,
        patch("dagster_uc.manage_user_code_deployments.build_and_push") as mock_build_and_push,
        patch("dagster_uc.manage_user_code_deployments.run_hook_scripts") as mock_run_hooks,
    ):
        build_push_container(
            deployment_name="my-proj--feat",
            branch_name="feat",
            image_prefix="example",
            config=config,
            use_sudo=False,
            tag="1.11.16-0",
        )

    mock_handler.update_dagster_workspace_yaml.assert_called_once()
    assert mock_build_and_push.call_args.kwargs["image_name"] == "example/my-proj--feat"
    template_vars = mock_run_hooks.call_args.args[1]
    assert template_vars["image_name"] == "example/my-proj--feat"
    assert template_vars["full_image"] == "dagster-uc.dev.acr.io/example/my-proj--feat:1.11.16-0"
