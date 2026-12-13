from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

import dagster_uc.manage_user_code_deployments as cli
from dagster_uc.config import load_config


def test_wait_for_code_pods_returns_when_pods_appear() -> None:
    """Verify _wait_for_code_pods polls until pods appear and returns them."""
    mock_pod = MagicMock(name="pod")
    mock_handler = MagicMock()
    mock_handler.api.get.side_effect = [[], [], [mock_pod]]

    with (
        patch.object(cli, "handler", mock_handler, create=True),
        patch.object(cli.time, "sleep") as mock_sleep,
        patch.object(cli.time, "monotonic", side_effect=[0.0, 1.0, 3.0]),
    ):
        pods = cli._wait_for_code_pods("my-deploy", "dagster", timeout=40, poll_interval=2)

    assert pods == [mock_pod]
    assert mock_sleep.call_count == 2


def test_wait_for_code_pods_raises_timeout_when_no_pods_appear() -> None:
    """Verify _wait_for_code_pods raises TimeoutError instead of hanging forever."""
    mock_handler = MagicMock()
    mock_handler.api.get.return_value = []

    with (
        patch.object(cli, "handler", mock_handler, create=True),
        patch.object(cli.time, "sleep"),
        patch.object(cli.time, "monotonic", side_effect=[0.0, 2.0, 5.0]),
        pytest.raises(TimeoutError, match="Timed out after 5s"),
    ):
        cli._wait_for_code_pods("my-deploy", "dagster", timeout=5, poll_interval=2)


@pytest.mark.parametrize(
    ("deployment_exists", "force", "pod_exists", "expected_timeout"),
    [
        (False, False, False, 240),  # new deployment -> full redeploy
        (True, True, True, 240),  # force -> full redeploy
        (True, False, False, 240),  # missing pod -> full redeploy
        (True, False, True, 40),  # existing deployment + pod -> no reload
    ],
)
def test_deployment_deploy_uses_correct_timeout(
    deployment_exists: bool,
    force: bool,
    pod_exists: bool,
    expected_timeout: int,
) -> None:
    """Verify full_redeploy_done selects the 240s vs 40s wait timeout accurately."""
    config = load_config("dev", path="tests/config/.config_user_code_deployments.yaml")
    mock_handler = MagicMock()
    mock_handler.config = config
    mock_handler.acquire_semaphore.return_value = True
    mock_handler._check_deployment_exists.return_value = deployment_exists
    mock_handler.check_if_code_pod_exists.return_value = pod_exists
    mock_pod = MagicMock()

    with (
        patch.object(cli, "config", config, create=True),
        patch.object(cli, "handler", mock_handler, create=True),
        patch.object(cli, "gen_tag", return_value="1.11.16-0"),
        patch.object(cli, "_wait_for_code_pods", return_value=[mock_pod]) as mock_wait,
        patch.object(cli, "check_deployment"),
        patch.object(cli.time, "sleep"),
    ):
        cli.deployment_deploy(
            force=force,
            skip_build=True,
            deployment_name_suffix="",
            deployment_name="my-deploy",
            reset_lock=False,
            use_sudo=False,
            ignore_check=True,
            extra_env_args=None,
            extra_build_args=None,
        )

    mock_wait.assert_called_once_with(
        deployment_name="my-deploy",
        namespace=config.kubernetes_config.namespace,
        timeout=expected_timeout,
    )
    mock_pod.wait.assert_called_once_with("condition=Ready", timeout=expected_timeout)
