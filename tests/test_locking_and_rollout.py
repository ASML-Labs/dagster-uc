from __future__ import annotations

from unittest.mock import MagicMock, patch

import kr8s
import pytest
import typer

import dagster_uc.manage_user_code_deployments as cli
from dagster_uc.config import DagsterUserCodeConfiguration, load_config


def _load_dev_config() -> DagsterUserCodeConfiguration:
    return load_config("dev", path="tests/config/.config_user_code_deployments.yaml")


def test_deployment_delete_single_acquires_lock() -> None:
    """Verify deployment delete acquires and releases the deployment lock."""
    config = _load_dev_config()
    mock_handler = MagicMock()
    mock_handler.config = config

    with (
        patch.object(cli, "config", config, create=True),
        patch.object(cli, "handler", mock_handler, create=True),
    ):
        cli.deployment_delete(
            delete_all=False,
            name="proj:feat",
            branch=None,
            reset_lock=True,
            lock_timeout=120,
        )

    mock_handler.deployment_lock.assert_called_once_with(
        name="proj--feat",
        reset_lock=True,
        lock_timeout=120,
    )
    mock_handler.deployment_lock.return_value.__enter__.assert_called_once()
    mock_handler.deployment_lock.return_value.__exit__.assert_called_once()
    mock_handler.remove_user_deployment_from_configmap.assert_called_once_with("proj--feat")
    mock_handler.deploy_to_k8s.assert_called_once_with(reload_dagster=True)


def test_deployment_delete_all_acquires_lock() -> None:
    """Verify deployment delete --all acquires and releases the deployment lock."""
    config = _load_dev_config()
    mock_handler = MagicMock()
    mock_handler.config = config

    with (
        patch.object(cli, "config", config, create=True),
        patch.object(cli, "handler", mock_handler, create=True),
    ):
        cli.deployment_delete(delete_all=True, reset_lock=False, lock_timeout=60)

    mock_handler.deployment_lock.assert_called_once_with(
        name="delete-all",
        reset_lock=False,
        lock_timeout=60,
    )
    mock_handler.deployment_lock.return_value.__enter__.assert_called_once()
    mock_handler.deployment_lock.return_value.__exit__.assert_called_once()
    mock_handler.remove_all_deployments.assert_called_once()
    mock_handler.deploy_to_k8s.assert_called_once_with(reload_dagster=True)


def test_deployment_revive_acquires_lock() -> None:
    """Verify deployment revive runs inside the deployment lock."""
    config = _load_dev_config()
    mock_handler = MagicMock()
    mock_handler.config = config
    mock_handler._check_deployment_exists.return_value = False

    with (
        patch.object(cli, "config", config, create=True),
        patch.object(cli, "handler", mock_handler, create=True),
    ):
        cli.deployment_revive(
            name="proj:feat",
            tag="1.11.16-0",
            reset_lock=True,
            lock_timeout=90,
        )

    mock_handler.deployment_lock.assert_called_once_with(
        name="proj--feat",
        reset_lock=True,
        lock_timeout=90,
    )
    mock_handler.deployment_lock.return_value.__enter__.assert_called_once()
    mock_handler.deployment_lock.return_value.__exit__.assert_called_once()
    mock_handler.add_user_deployment_to_configmap.assert_called_once()
    mock_handler.deploy_to_k8s.assert_called_once_with()


def test_deployment_deploy_delete_all_others_replaces_configmap_and_reloads() -> None:
    """Verify --delete-all-others replaces all deployments and forces full reload."""
    config = _load_dev_config()
    mock_handler = MagicMock()
    mock_handler.config = config
    mock_handler._check_deployment_exists.return_value = True
    mock_handler.check_if_code_pod_exists.return_value = True
    mock_pod = MagicMock()

    with (
        patch.object(cli, "config", config, create=True),
        patch.object(cli, "handler", mock_handler, create=True),
        patch.object(cli, "gen_tag", return_value="1.11.16-1"),
        patch.object(cli, "_wait_for_code_pods", return_value=[mock_pod]) as mock_wait,
        patch.object(cli, "check_deployment"),
        patch.object(cli.time, "sleep"),
    ):
        cli.deployment_deploy(
            force=False,
            skip_build=True,
            deployment_name_suffix="",
            deployment_name="my-deploy",
            reset_lock=False,
            use_sudo=False,
            ignore_check=True,
            extra_env_args=None,
            extra_build_args=None,
            delete_all_others=True,
        )

    mock_handler.replace_all_user_deployments_in_configmap.assert_called_once()
    mock_handler.add_user_deployment_to_configmap.assert_not_called()
    mock_handler.upsert_user_deployment_in_configmap.assert_not_called()
    mock_handler.deploy_to_k8s.assert_called_once_with(reload_dagster=True)
    mock_wait.assert_called_once_with(
        deployment_name="my-deploy",
        namespace=config.kubernetes_config.namespace,
        timeout=240,
    )


def test_deployment_deploy_exits_nonzero_when_no_pod_becomes_ready() -> None:
    """Verify deployment_deploy exits 1 when pod readiness fails instead of exiting 0."""
    config = _load_dev_config()
    mock_handler = MagicMock()
    mock_handler.config = config
    mock_handler._check_deployment_exists.return_value = True
    mock_handler.check_if_code_pod_exists.return_value = True
    mock_pod = MagicMock()
    mock_pod.name = "my-deploy-abc"
    mock_pod.wait.side_effect = TimeoutError("pod not ready")

    with (
        patch.object(cli, "config", config, create=True),
        patch.object(cli, "handler", mock_handler, create=True),
        patch.object(cli, "gen_tag", return_value="1.11.16-1"),
        patch.object(cli, "_wait_for_code_pods", return_value=[mock_pod]),
        patch.object(cli, "check_deployment") as mock_check,
        patch.object(cli.time, "sleep"),
        pytest.raises(typer.Exit) as exc_info,
    ):
        cli.deployment_deploy(
            force=False,
            skip_build=True,
            deployment_name_suffix="",
            deployment_name="my-deploy",
            reset_lock=False,
            use_sudo=False,
            ignore_check=True,
            extra_env_args=None,
            extra_build_args=None,
        )

    assert exc_info.value.exit_code == 1
    mock_check.assert_called_once_with("my-deploy", timeout=10)


def test_deployment_deploy_succeeds_if_new_pod_ready_while_old_pod_disappears() -> None:
    """Verify rolling update succeeds if one pod becomes Ready even if an old pod vanishes."""
    config = _load_dev_config()
    mock_handler = MagicMock()
    mock_handler.config = config
    mock_handler._check_deployment_exists.return_value = True
    mock_handler.check_if_code_pod_exists.return_value = True
    old_pod = MagicMock()
    old_pod.wait.side_effect = kr8s.NotFoundError("deleted")
    new_pod = MagicMock()

    with (
        patch.object(cli, "config", config, create=True),
        patch.object(cli, "handler", mock_handler, create=True),
        patch.object(cli, "gen_tag", return_value="1.11.16-1"),
        patch.object(cli, "_wait_for_code_pods", return_value=[old_pod, new_pod]),
        patch.object(cli, "check_deployment") as mock_check,
        patch.object(cli.time, "sleep"),
    ):
        cli.deployment_deploy(
            force=False,
            skip_build=True,
            deployment_name_suffix="",
            deployment_name="my-deploy",
            reset_lock=False,
            use_sudo=False,
            ignore_check=True,
            extra_env_args=None,
            extra_build_args=None,
        )

    mock_check.assert_called_once_with("my-deploy")


def test_deployment_deploy_exits_nonzero_when_new_pod_fails_during_rolling_update() -> None:
    """Verify rolling update fails if old pod is Ready but new pod fails readiness."""
    config = _load_dev_config()
    mock_handler = MagicMock()
    mock_handler.config = config
    mock_handler._check_deployment_exists.return_value = True
    mock_handler.check_if_code_pod_exists.return_value = True
    old_pod = MagicMock()
    old_pod.metadata = {}
    new_pod = MagicMock()
    new_pod.metadata = {}
    new_pod.name = "my-deploy-new"
    new_pod.wait.side_effect = TimeoutError("new pod not ready")

    with (
        patch.object(cli, "config", config, create=True),
        patch.object(cli, "handler", mock_handler, create=True),
        patch.object(cli, "gen_tag", return_value="1.11.16-1"),
        patch.object(cli, "_wait_for_code_pods", return_value=[old_pod, new_pod]),
        patch.object(cli, "check_deployment") as mock_check,
        patch.object(cli.time, "sleep"),
        pytest.raises(typer.Exit) as exc_info,
    ):
        cli.deployment_deploy(
            force=False,
            skip_build=True,
            deployment_name_suffix="",
            deployment_name="my-deploy",
            reset_lock=False,
            use_sudo=False,
            ignore_check=True,
            extra_env_args=None,
            extra_build_args=None,
        )

    assert exc_info.value.exit_code == 1
    mock_check.assert_called_once_with("my-deploy", timeout=10)


def test_deployment_deploy_skips_terminating_pods_during_readiness_wait() -> None:
    """Verify terminating pods (with deletionTimestamp) are skipped during readiness wait."""
    config = _load_dev_config()
    mock_handler = MagicMock()
    mock_handler.config = config
    mock_handler._check_deployment_exists.return_value = True
    mock_handler.check_if_code_pod_exists.return_value = True
    terminating_pod = MagicMock()
    terminating_pod.metadata = {"deletionTimestamp": "2026-12-25T12:00:00Z"}
    new_pod = MagicMock()
    new_pod.metadata = {}

    with (
        patch.object(cli, "config", config, create=True),
        patch.object(cli, "handler", mock_handler, create=True),
        patch.object(cli, "gen_tag", return_value="1.11.16-1"),
        patch.object(cli, "_wait_for_code_pods", return_value=[terminating_pod, new_pod]),
        patch.object(cli, "check_deployment") as mock_check,
        patch.object(cli.time, "sleep"),
    ):
        cli.deployment_deploy(
            force=False,
            skip_build=True,
            deployment_name_suffix="",
            deployment_name="my-deploy",
            reset_lock=False,
            use_sudo=False,
            ignore_check=True,
            extra_env_args=None,
            extra_build_args=None,
        )

    terminating_pod.wait.assert_not_called()
    new_pod.wait.assert_called_once()
    mock_check.assert_called_once_with("my-deploy")


def test_check_deployment_exits_nonzero_when_no_pods_found() -> None:
    """Verify check_deployment exits 1 when no pods match the deployment."""
    config = _load_dev_config()
    mock_handler = MagicMock()
    mock_handler.config = config
    mock_handler._check_deployment_exists.return_value = True
    mock_handler.api.get.return_value = []

    with (
        patch.object(cli, "config", config, create=True),
        patch.object(cli, "handler", mock_handler, create=True),
        pytest.raises(typer.Exit) as exc_info,
    ):
        cli.check_deployment(name="my-deploy", timeout=5)

    assert exc_info.value.exit_code == 1


def test_check_deployment_exits_nonzero_when_code_server_never_starts() -> None:
    """Verify check_deployment exits 1 if pod logs end without code server starting."""
    config = _load_dev_config()
    mock_handler = MagicMock()
    mock_handler.config = config
    mock_handler._check_deployment_exists.return_value = True
    mock_pod = MagicMock()
    mock_pod.logs.return_value = ["ImportError: cannot import name foo"]
    mock_handler.api.get.return_value = [mock_pod]

    with (
        patch.object(cli, "config", config, create=True),
        patch.object(cli, "handler", mock_handler, create=True),
        pytest.raises(typer.Exit) as exc_info,
    ):
        cli.check_deployment(name="my-deploy", timeout=5)

    assert exc_info.value.exit_code == 1


def test_check_deployment_exits_nonzero_on_log_stream_timeout() -> None:
    """Verify check_deployment exits 1 when log streaming times out."""
    config = _load_dev_config()
    mock_handler = MagicMock()
    mock_handler.config = config
    mock_handler._check_deployment_exists.return_value = True
    mock_pod = MagicMock()
    mock_pod.logs.side_effect = TimeoutError("log stream timed out")
    mock_handler.api.get.return_value = [mock_pod]

    with (
        patch.object(cli, "config", config, create=True),
        patch.object(cli, "handler", mock_handler, create=True),
        pytest.raises(typer.Exit) as exc_info,
    ):
        cli.check_deployment(name="my-deploy", timeout=5)

    assert exc_info.value.exit_code == 1


def test_check_deployment_succeeds_when_code_server_starts() -> None:
    """Verify check_deployment exits normally once Dagster code server starts."""
    config = _load_dev_config()
    mock_handler = MagicMock()
    mock_handler.config = config
    mock_handler._check_deployment_exists.return_value = True
    mock_pod = MagicMock()
    mock_pod.logs.return_value = ["Booting...", "Started Dagster code server for file repo.py"]
    mock_handler.api.get.return_value = [mock_pod]

    with (
        patch.object(cli, "config", config, create=True),
        patch.object(cli, "handler", mock_handler, create=True),
    ):
        cli.check_deployment(name="my-deploy", timeout=5)
