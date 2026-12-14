"""Tests for hook template variable substitution."""

import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest

import dagster_uc.manage_user_code_deployments as cli
from dagster_uc.config import DeploymentHooks, HookScript, PreDeploymentHookScript, load_config
from dagster_uc.manage_user_code_deployments import (
    HOOK_TEMPLATE_PATTERN,
    render_hook_template,
    run_hook_script,
    run_hook_scripts,
)


class TestRenderHookTemplate:
    """Tests for the render_hook_template function."""

    def test_simple_variable_substitution_lowercase(self):
        """Test that {{ variable }} is replaced with its value (lowercase)."""
        template_vars = {"environment": "dev"}
        result = render_hook_template("{{ environment }}", template_vars)
        assert result == "dev"

    def test_simple_variable_substitution_uppercase(self):
        """Test that {{ VARIABLE }} is replaced with its value (uppercase)."""
        template_vars = {"environment": "dev"}
        result = render_hook_template("{{ ENVIRONMENT }}", template_vars)
        assert result == "dev"

    def test_simple_variable_substitution_mixed_case(self):
        """Test that {{ Variable }} is replaced with its value (mixed case)."""
        template_vars = {"environment": "dev"}
        result = render_hook_template("{{ Environment }}", template_vars)
        assert result == "dev"

    def test_variable_in_larger_string(self):
        """Test that variables work when embedded in larger strings."""
        template_vars = {"environment": "dev"}
        result = render_hook_template("environment={{ environment }}", template_vars)
        assert result == "environment=dev"

    def test_multiple_variables_in_one_string(self):
        """Test multiple placeholders in a single string."""
        template_vars = {"image": "myimage", "tag": "v1.0"}
        result = render_hook_template("{{ image }}:{{ tag }}", template_vars)
        assert result == "myimage:v1.0"

    def test_no_whitespace_inside_braces(self):
        """Test that {{VAR}} works (no whitespace)."""
        template_vars = {"var": "value"}
        result = render_hook_template("{{var}}", template_vars)
        assert result == "value"

    def test_whitespace_inside_braces(self):
        """Test that {{ var }} works (with whitespace)."""
        template_vars = {"var": "value"}
        result = render_hook_template("{{ var }}", template_vars)
        assert result == "value"

    def test_extra_whitespace_inside_braces(self):
        """Test that {{   var   }} works (extra whitespace)."""
        template_vars = {"var": "value"}
        result = render_hook_template("{{   var   }}", template_vars)
        assert result == "value"

    def test_unknown_variable_raises_error(self):
        """Test that unknown variables raise ValueError."""
        template_vars = {"known": "value"}
        with pytest.raises(ValueError) as exc_info:
            render_hook_template("{{ unknown }}", template_vars)
        assert "unknown" in str(exc_info.value)
        assert "Available variables" in str(exc_info.value)
        assert "known" in str(exc_info.value)

    def test_unknown_variable_uppercase_raises_error(self):
        """Test that unknown uppercase variables raise ValueError."""
        template_vars = {"environment": "dev"}
        with pytest.raises(ValueError) as exc_info:
            render_hook_template("{{ FOOBAR }}", template_vars)
        assert "FOOBAR" in str(exc_info.value)

    def test_no_placeholders_returns_unchanged(self):
        """Test that strings without placeholders are returned unchanged."""
        template_vars = {"var": "value"}
        result = render_hook_template("plain string", template_vars)
        assert result == "plain string"

    def test_empty_string(self):
        """Test that empty string works."""
        template_vars = {"var": "value"}
        result = render_hook_template("", template_vars)
        assert result == ""

    def test_all_canonical_variables(self):
        """Test all canonical variables."""
        template_vars = {
            "image_name": "myproject--feat-branch",
            "image_tag": "0.1.0+branch.feat-branch.abc123",
            "full_image": "ghcr.io/myorg/myproject--feat-branch:0.1.0+branch.feat-branch.abc123",
            "deployment_name": "my-deployment",
            "branch_name": "feat-branch",
            "registry": "ghcr.io/myorg",
            "environment": "dev",
        }
        # Test lowercase
        assert render_hook_template("{{ image_name }}", template_vars) == "myproject--feat-branch"
        assert (
            render_hook_template("{{ image_tag }}", template_vars)
            == "0.1.0+branch.feat-branch.abc123"
        )
        assert (
            render_hook_template("{{ full_image }}", template_vars)
            == "ghcr.io/myorg/myproject--feat-branch:0.1.0+branch.feat-branch.abc123"
        )
        assert render_hook_template("{{ deployment_name }}", template_vars) == "my-deployment"
        assert render_hook_template("{{ branch_name }}", template_vars) == "feat-branch"
        assert render_hook_template("{{ registry }}", template_vars) == "ghcr.io/myorg"
        assert render_hook_template("{{ environment }}", template_vars) == "dev"

    def test_all_canonical_variables_uppercase(self):
        """Test all canonical variables in uppercase."""
        template_vars = {
            "image_name": "myproject--feat-branch",
            "image_tag": "0.1.0",
            "full_image": "registry.io/myproject--feat-branch:0.1.0",
            "deployment_name": "my-deployment",
            "branch_name": "feat-branch",
            "registry": "registry.io",
            "environment": "dev",
        }
        # Test uppercase
        assert render_hook_template("{{ IMAGE_NAME }}", template_vars) == "myproject--feat-branch"
        assert render_hook_template("{{ IMAGE_TAG }}", template_vars) == "0.1.0"
        assert (
            render_hook_template("{{ FULL_IMAGE }}", template_vars)
            == "registry.io/myproject--feat-branch:0.1.0"
        )
        assert render_hook_template("{{ DEPLOYMENT_NAME }}", template_vars) == "my-deployment"
        assert render_hook_template("{{ BRANCH_NAME }}", template_vars) == "feat-branch"
        assert render_hook_template("{{ REGISTRY }}", template_vars) == "registry.io"
        assert render_hook_template("{{ ENVIRONMENT }}", template_vars) == "dev"

    def test_complex_real_world_example(self):
        """Test a complex real-world example."""
        template_vars = {
            "full_image": "ghcr.io/myorg/myapp:v1.0.0",
            "deployment_name": "my-deployment",
            "environment": "prod",
        }
        result = render_hook_template(
            "--image {{ full_image }} --deployment {{ deployment_name }} --env {{ environment }}",
            template_vars,
        )
        assert result == "--image ghcr.io/myorg/myapp:v1.0.0 --deployment my-deployment --env prod"


class TestHookPattern:
    """Tests for the HOOK_TEMPLATE_PATTERN regex."""

    def test_pattern_matches_double_braces(self):
        """Test that the pattern matches {{ VAR }}."""
        assert HOOK_TEMPLATE_PATTERN.search("{{ var }}") is not None

    def test_pattern_captures_variable_name(self):
        """Test that the pattern captures the variable name."""
        match = HOOK_TEMPLATE_PATTERN.search("{{ var }}")
        assert match is not None
        assert match.group(1) == "var"

    def test_pattern_matches_with_whitespace(self):
        """Test that the pattern matches with whitespace."""
        match = HOOK_TEMPLATE_PATTERN.search("{{ var }}")
        assert match is not None
        assert match.group(1) == "var"

    def test_pattern_matches_without_whitespace(self):
        """Test that the pattern matches without whitespace."""
        match = HOOK_TEMPLATE_PATTERN.search("{{var}}")
        assert match is not None
        assert match.group(1) == "var"

    def test_pattern_matches_underscores(self):
        """Test that the pattern matches variables with underscores."""
        match = HOOK_TEMPLATE_PATTERN.search("{{ full_image }}")
        assert match is not None
        assert match.group(1) == "full_image"

    def test_pattern_does_not_match_single_brace(self):
        """Test that the pattern doesn't match single braces."""
        assert HOOK_TEMPLATE_PATTERN.search("{ var }") is None
        assert HOOK_TEMPLATE_PATTERN.search("{{ var ") is None
        assert HOOK_TEMPLATE_PATTERN.search("var }}") is None


class TestCaseInsensitiveVariables:
    """Tests for case-insensitive hook template variable lookup."""

    def test_lowercase_variable(self):
        """Test lowercase variable names."""
        template_vars = {"environment": "dev"}
        result = render_hook_template("{{ environment }}", template_vars)
        assert result == "dev"

    def test_uppercase_variable(self):
        """Test uppercase variable names."""
        template_vars = {"environment": "dev"}
        result = render_hook_template("{{ ENVIRONMENT }}", template_vars)
        assert result == "dev"

    def test_mixed_case_variable(self):
        """Test mixed case variable names."""
        template_vars = {"environment": "dev"}
        result = render_hook_template("{{ Environment }}", template_vars)
        assert result == "dev"


class TestEmbeddedSubstitution:
    """Tests for embedded template substitution."""

    def test_embedded_lowercase(self):
        """Test embedded substitution with lowercase."""
        template_vars = {"environment": "dev"}
        result = render_hook_template("environment={{ environment }}", template_vars)
        assert result == "environment=dev"

    def test_embedded_uppercase(self):
        """Test embedded substitution with uppercase."""
        template_vars = {"environment": "dev"}
        result = render_hook_template("environment={{ ENVIRONMENT }}", template_vars)
        assert result == "environment=dev"

    def test_full_image_substitution(self):
        """Test full image substitution."""
        template_vars = {"full_image": "example.azurecr.io/simba/foo:123"}
        result = render_hook_template("imageName={{ FULL_IMAGE }}", template_vars)
        assert result == "imageName=example.azurecr.io/simba/foo:123"


class TestWhitespaceVariations:
    """Tests for optional whitespace in template variables."""

    def test_no_whitespace(self):
        """Test {{VAR}} without whitespace."""
        template_vars = {"var": "value"}
        result = render_hook_template("{{var}}", template_vars)
        assert result == "value"

    def test_single_space(self):
        """Test {{ VAR }} with single space."""
        template_vars = {"var": "value"}
        result = render_hook_template("{{ var }}", template_vars)
        assert result == "value"

    def test_extra_whitespace(self):
        """Test {{   VAR   }} with extra whitespace."""
        template_vars = {"var": "value"}
        result = render_hook_template("{{   var   }}", template_vars)
        assert result == "value"


class TestMultiplePlaceholders:
    """Tests for multiple placeholders in one string."""

    def test_multiple_placeholders(self):
        """Test multiple placeholders in one string."""
        template_vars = {"env": "dev", "image": "myimage"}
        result = render_hook_template("env={{ env }} image={{ image }}", template_vars)
        assert result == "env=dev image=myimage"

    def test_multiple_same_placeholder(self):
        """Test same placeholder used multiple times."""
        template_vars = {"var": "value"}
        result = render_hook_template("{{ var }} and {{ var }}", template_vars)
        assert result == "value and value"


class TestScriptPathInterpolation:
    """Tests for script path interpolation."""

    def test_script_path_with_variable(self):
        """Test script path with template variable."""
        template_vars = {"environment": "prod"}
        result = render_hook_template("scripts/{{ environment }}/deploy.py", template_vars)
        assert result == "scripts/prod/deploy.py"

    def test_script_path_uppercase_variable(self):
        """Test script path with uppercase template variable."""
        template_vars = {"environment": "prod"}
        result = render_hook_template("scripts/{{ ENVIRONMENT }}/deploy.py", template_vars)
        assert result == "scripts/prod/deploy.py"


class TestUnknownVariables:
    """Tests for unknown variable handling."""

    def test_unknown_variable_raises_error_with_available(self):
        """Test that unknown variables raise ValueError with available variables."""
        template_vars = {"known": "value"}
        with pytest.raises(ValueError) as exc_info:
            render_hook_template("{{ unknown }}", template_vars)
        error_msg = str(exc_info.value)
        assert "unknown" in error_msg
        assert "Available variables" in error_msg
        assert "known" in error_msg

    def test_unknown_variable_case_insensitive_error(self):
        """Test that unknown variables raise error regardless of case."""
        template_vars = {"environment": "dev"}
        with pytest.raises(ValueError) as exc_info:
            render_hook_template("{{ FOOBAR }}", template_vars)
        assert "FOOBAR" in str(exc_info.value)

    def test_unknown_variable_does_not_reach_subprocess(self):
        """Test that unknown variables fail before subprocess execution."""
        hook = HookScript(script="echo hello", args=["{{ unknown_var }}"])
        template_vars = {"environment": "dev"}

        with pytest.raises(ValueError) as exc_info:
            run_hook_script(hook, template_vars)
        assert "unknown_var" in str(exc_info.value)


class TestNoPlaceholders:
    """Tests for hooks without placeholders."""

    def test_no_placeholders_remains_unchanged(self):
        """Test that strings without placeholders remain unchanged."""
        template_vars = {"environment": "dev"}
        result = render_hook_template("plain string", template_vars)
        assert result == "plain string"

    def test_empty_args_list(self):
        """Test hook with empty args list."""
        hook = HookScript(script="tests/test_hooks.py", args=[])

        with patch("dagster_uc.manage_user_code_deployments.subprocess.run") as mock_run:
            mock_result = MagicMock()
            mock_result.stdout = ""
            mock_result.stderr = ""
            mock_result.returncode = 0
            mock_run.return_value = mock_result

            result = run_hook_script(hook, {})
            assert result is True


class TestUnresolvedPlaceholderValidation:
    """Tests for defensive validation of unresolved placeholders."""

    def test_unresolved_placeholder_raises_error(self):
        """Test that unresolved placeholders raise ValueError."""
        template_vars = {"known": "value"}
        with pytest.raises(ValueError) as exc_info:
            render_hook_template("{{ unknown }}", template_vars)
        error_msg = str(exc_info.value)
        assert "Unresolved" in error_msg or "Unknown" in error_msg


class TestOSEnvironmentVariables:
    """Tests to ensure ${...} config substitution continues to work."""

    def test_dollar_syntax_not_affected(self):
        """Test that ${...} syntax is not affected by hook template changes."""
        template_vars = {"var": "value"}
        result = render_hook_template("${CONTAINER_REGISTRY}", template_vars)
        # ${...} should remain unchanged
        assert result == "${CONTAINER_REGISTRY}"


class TestSubprocessArguments:
    """Tests for subprocess argument rendering."""

    def test_subprocess_receives_rendered_args(self):
        """Test that subprocess receives fully rendered arguments."""
        hook = HookScript(
            script="scripts/deploy.py",
            args=[
                "--param",
                "environment={{ ENVIRONMENT }}",
                "--param",
                "imageName={{ FULL_IMAGE }}",
            ],
        )
        template_vars = {
            "environment": "dev",
            "full_image": "example.azurecr.io/simba/foo:123",
        }

        with patch("dagster_uc.manage_user_code_deployments.subprocess.run") as mock_run:
            mock_result = MagicMock()
            mock_result.stdout = ""
            mock_result.stderr = ""
            mock_result.returncode = 0
            mock_run.return_value = mock_result

            result = run_hook_script(hook, template_vars)

            # Verify subprocess.run was called with rendered arguments
            assert mock_run.called
            call_args = mock_run.call_args[0][0]

            # Check the command contains the rendered values
            assert "scripts/deploy.py" in call_args
            assert "--param" in call_args
            assert "environment=dev" in call_args
            assert "imageName=example.azurecr.io/simba/foo:123" in call_args

            # Ensure no unresolved placeholders
            for arg in call_args:
                assert "{{" not in arg

            assert result is True

    def test_subprocess_receives_rendered_script_path(self):
        """Test that subprocess receives rendered script path."""
        hook = HookScript(
            script="scripts/{{ environment }}/deploy.py",
            args=[],
        )
        template_vars = {"environment": "prod"}

        with patch("dagster_uc.manage_user_code_deployments.subprocess.run") as mock_run:
            mock_result = MagicMock()
            mock_result.stdout = ""
            mock_result.stderr = ""
            mock_result.returncode = 0
            mock_run.return_value = mock_result

            result = run_hook_script(hook, template_vars)

            # Verify the script path is rendered
            assert mock_run.called
            call_args = mock_run.call_args[0][0]
            assert "scripts/prod/deploy.py" in call_args
            assert "{{" not in call_args[0]  # Script path should not have placeholders

            assert result is True

    def test_run_hook_script_uses_sys_executable(self):
        """Test that .py hook scripts are executed with sys.executable by default."""
        hook = HookScript(script="scripts/deploy.py", args=["--flag"])

        with patch("dagster_uc.manage_user_code_deployments.subprocess.run") as mock_run:
            mock_result = MagicMock()
            mock_result.stdout = ""
            mock_result.stderr = ""
            mock_result.returncode = 0
            mock_run.return_value = mock_result

            result = run_hook_script(hook, {})

            assert result is True
            call_args = mock_run.call_args[0][0]
            assert call_args == [sys.executable, "scripts/deploy.py", "--flag"]

    def test_run_hook_script_runs_non_python_binary_directly(self):
        """Test that non-.py hooks (e.g. compiled Rust binaries) run directly when executable is omitted."""
        hook = HookScript(script="./target/release/promote-image", args=["--tag", "1.0"])

        with patch("dagster_uc.manage_user_code_deployments.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="", stderr="", returncode=0)

            result = run_hook_script(hook, {})

            assert result is True
            assert mock_run.call_args[0][0] == [
                "./target/release/promote-image",
                "--tag",
                "1.0",
            ]

    def test_run_hook_script_uses_explicit_executable(self):
        """Test that an explicit executable (e.g. bash, cargo) is prepended to the command."""
        hook = HookScript(executable="bash", script="scripts/promote.sh", args=["--env", "dev"])

        with patch("dagster_uc.manage_user_code_deployments.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="", stderr="", returncode=0)

            result = run_hook_script(hook, {})

            assert result is True
            assert mock_run.call_args[0][0] == ["bash", "scripts/promote.sh", "--env", "dev"]

    def test_run_hook_script_executable_without_script_runs_command(self):
        """Test that executable without script (e.g. cargo run) runs instead of silently skipping."""
        hook = HookScript(
            executable="cargo",
            args=["run", "--bin", "promote", "--", "{{ environment }}"],
        )

        with patch("dagster_uc.manage_user_code_deployments.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="", stderr="", returncode=0)

            result = run_hook_script(hook, {"environment": "dev"})

            assert result is True
            mock_run.assert_called_once()
            assert mock_run.call_args[0][0] == ["cargo", "run", "--bin", "promote", "--", "dev"]

    def test_run_hook_script_renders_template_in_executable(self):
        """Test that hook.executable supports template variable substitution."""
        hook = HookScript(
            executable="tools/{{ environment }}/runner",
            script="scripts/check.sh",
            args=[],
        )

        with patch("dagster_uc.manage_user_code_deployments.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="", stderr="", returncode=0)

            result = run_hook_script(hook, {"environment": "prod"})

            assert result is True
            assert mock_run.call_args[0][0] == ["tools/prod/runner", "scripts/check.sh"]

    def test_run_hook_script_empty_hook_warns_and_skips(self, caplog: pytest.LogCaptureFixture):
        """Test that an empty HookScript (no script or executable) logs a warning and skips."""
        hook = HookScript()

        with (
            patch("dagster_uc.manage_user_code_deployments.subprocess.run") as mock_run,
            caplog.at_level("WARNING"),
        ):
            result = run_hook_script(hook, {})

        assert result is True
        mock_run.assert_not_called()
        assert "Empty hook entry" in caplog.text


class TestHookScriptConfig:
    """Tests for HookScript and PreDeploymentHookScript configuration fields."""

    def test_hook_script_defaults_optional_and_no_build_required(self):
        """Test that HookScript (post-deployment) defaults required and build_required to False."""
        hook = HookScript(script="scripts/notify.py")
        assert hook.executable is None
        assert hook.required is False
        assert hook.build_required is False

    def test_pre_deployment_hook_defaults_required_and_build_required_true(self):
        """Test that PreDeploymentHookScript defaults required and build_required to True."""
        hook = PreDeploymentHookScript(script="scripts/check.py")
        assert hook.executable is None
        assert hook.required is True
        assert hook.build_required is True

    def test_pre_deployment_hook_overrides_false(self):
        """Test that required and build_required can be overridden to False."""
        hook = PreDeploymentHookScript(
            script="scripts/check.py",
            executable="python3",
            required=False,
            build_required=False,
        )
        assert hook.executable == "python3"
        assert hook.required is False
        assert hook.build_required is False

    def test_deployment_hooks_model_validate_asymmetric_defaults(self):
        """Test that raw dict/YAML deserialization applies distinct pre vs post defaults."""
        hooks = DeploymentHooks.model_validate(
            {
                "pre_deployment": [{"script": "scripts/pre.py"}],
                "post_deployment": [{"script": "scripts/post.py"}],
            },
        )
        assert hooks.pre_deployment[0].required is True
        assert hooks.pre_deployment[0].build_required is True
        assert hooks.post_deployment[0].required is False
        assert hooks.post_deployment[0].build_required is False


class TestRunHookScriptsOptions:
    """Tests for required and build_required behavior in run_hook_scripts."""

    def test_required_hook_failure_raises_and_stops_later_hooks(self):
        """Test that a failing required hook raises RuntimeError and stops later hooks."""
        hooks = [
            PreDeploymentHookScript(script="scripts/first.py", required=True),
            PreDeploymentHookScript(script="scripts/second.py", required=True),
        ]
        failed_exc = subprocess.CalledProcessError(returncode=1, cmd=["python", "scripts/first.py"])

        with (
            patch(
                "dagster_uc.manage_user_code_deployments.subprocess.run",
                side_effect=failed_exc,
            ) as mock_run,
            pytest.raises(RuntimeError, match="scripts/first.py"),
        ):
            run_hook_scripts(hooks, {})

        assert mock_run.call_count == 1

    def test_optional_hook_failure_continues_to_subsequent_hooks(self):
        """Test that a failing hook with required=False logs and continues to subsequent hooks."""
        hooks = [
            PreDeploymentHookScript(script="scripts/optional.py", required=False),
            PreDeploymentHookScript(script="scripts/next.py", required=True),
        ]
        failed_exc = subprocess.CalledProcessError(
            returncode=1,
            cmd=["python", "scripts/optional.py"],
        )
        ok_result = MagicMock(stdout="", stderr="", returncode=0)

        with patch(
            "dagster_uc.manage_user_code_deployments.subprocess.run",
            side_effect=[failed_exc, ok_result],
        ) as mock_run:
            result = run_hook_scripts(hooks, {})

        assert mock_run.call_count == 2
        assert result is False

    def test_post_deployment_default_hook_does_not_raise_on_failure(self):
        """Test that a default HookScript (required=False) does not raise on failure."""
        hooks = [HookScript(script="scripts/notify.py")]
        failed_exc = subprocess.CalledProcessError(
            returncode=1,
            cmd=["python", "scripts/notify.py"],
        )

        with patch(
            "dagster_uc.manage_user_code_deployments.subprocess.run",
            side_effect=failed_exc,
        ):
            result = run_hook_scripts(hooks, {})

        assert result is False

    def test_skip_build_skips_build_required_hooks_only(self):
        """Test that skip_build=True skips build_required=True hooks and runs build_required=False hooks."""
        hooks = [
            PreDeploymentHookScript(script="scripts/promote_image.py", build_required=True),
            PreDeploymentHookScript(script="scripts/validate_cluster.py", build_required=False),
        ]
        ok_result = MagicMock(stdout="", stderr="", returncode=0)

        with patch(
            "dagster_uc.manage_user_code_deployments.subprocess.run",
            return_value=ok_result,
        ) as mock_run:
            result = run_hook_scripts(hooks, {}, skip_build=True)

        assert result is True
        mock_run.assert_called_once()
        assert mock_run.call_args[0][0][1] == "scripts/validate_cluster.py"

    def test_template_value_error_in_optional_hook_does_not_raise(self):
        """Test that unknown template variable in required=False hook logs and continues."""
        hooks = [
            HookScript(script="scripts/notify.py", args=["{{ typo_var }}"], required=False),
            HookScript(script="scripts/after.py", required=False),
        ]
        ok_result = MagicMock(stdout="", stderr="", returncode=0)

        with patch(
            "dagster_uc.manage_user_code_deployments.subprocess.run",
            return_value=ok_result,
        ) as mock_run:
            result = run_hook_scripts(hooks, {"environment": "dev"})

        assert result is False
        mock_run.assert_called_once()
        assert mock_run.call_args[0][0][1] == "scripts/after.py"

    def test_template_value_error_in_required_hook_raises(self):
        """Test that unknown template variable in required=True hook raises ValueError."""
        hooks = [PreDeploymentHookScript(script="scripts/gate.py", args=["{{ typo_var }}"])]

        with pytest.raises(ValueError, match="typo_var"):
            run_hook_scripts(hooks, {"environment": "dev"})


class TestDeploymentDeployHooks:
    """Tests for pre-deployment and post-deployment hook orchestration in deployment_deploy."""

    def _run_deploy(
        self,
        *,
        pre_hooks: list[PreDeploymentHookScript] | None = None,
        post_hooks: list[HookScript] | None = None,
        skip_build: bool = False,
        subprocess_side_effect: Exception | None = None,
    ) -> tuple[MagicMock, MagicMock, MagicMock, MagicMock]:
        config = load_config("dev", path="tests/config/.config_user_code_deployments.yaml")
        config.hooks.pre_deployment = pre_hooks or []
        config.hooks.post_deployment = post_hooks or []

        mock_handler = MagicMock()
        mock_handler.config = config
        mock_handler.acquire_semaphore.return_value = True
        mock_handler._check_deployment_exists.return_value = False
        mock_pod = MagicMock()

        ok_result = MagicMock(stdout="", stderr="", returncode=0)

        with (
            patch.object(cli, "config", config, create=True),
            patch.object(cli, "handler", mock_handler, create=True),
            patch.object(cli, "gen_tag", return_value="1.11.16-0"),
            patch.object(cli, "build_push_container") as mock_build_push,
            patch.object(cli, "_wait_for_code_pods", return_value=[mock_pod]),
            patch.object(cli, "check_deployment") as mock_check,
            patch.object(cli.time, "sleep"),
            patch(
                "dagster_uc.manage_user_code_deployments.subprocess.run",
                side_effect=subprocess_side_effect,
                return_value=ok_result,
            ) as mock_run,
        ):
            cli.deployment_deploy(
                force=False,
                skip_build=skip_build,
                deployment_name_suffix="",
                deployment_name="my-deploy",
                reset_lock=False,
                use_sudo=False,
                ignore_check=True,
                extra_env_args=None,
                extra_build_args=None,
            )
            return mock_handler, mock_build_push, mock_check, mock_run

    def test_required_pre_hook_failure_aborts_deploy_and_releases_semaphore(self):
        """Test that a failing required pre-deployment hook aborts before K8s deploy and releases lock."""
        config = load_config("dev", path="tests/config/.config_user_code_deployments.yaml")
        config.hooks.pre_deployment = [PreDeploymentHookScript(script="scripts/gate.py")]

        mock_handler = MagicMock()
        mock_handler.config = config
        mock_handler.acquire_semaphore.return_value = True
        failed_exc = subprocess.CalledProcessError(returncode=1, cmd=["python", "scripts/gate.py"])

        with (
            patch.object(cli, "config", config, create=True),
            patch.object(cli, "handler", mock_handler, create=True),
            patch.object(cli, "gen_tag", return_value="1.11.16-0"),
            patch.object(cli, "build_push_container"),
            patch.object(cli, "_wait_for_code_pods", return_value=[MagicMock()]),
            patch.object(cli, "check_deployment"),
            patch.object(cli.time, "sleep"),
            patch("dagster_uc.manage_user_code_deployments.subprocess.run", side_effect=failed_exc),
            pytest.raises(RuntimeError, match="scripts/gate.py"),
        ):
            cli.deployment_deploy(
                force=False,
                skip_build=False,
                deployment_name_suffix="",
                deployment_name="my-deploy",
                reset_lock=False,
                use_sudo=False,
                ignore_check=True,
                extra_env_args=None,
                extra_build_args=None,
            )

        mock_handler.deploy_to_k8s.assert_not_called()
        mock_handler.release_semaphore.assert_called_once()

    def test_optional_pre_hook_failure_allows_deploy_to_continue(self):
        """Test that a failing pre-deployment hook with required=False does not block deployment."""
        failed_exc = subprocess.CalledProcessError(returncode=1, cmd=["python", "scripts/opt.py"])
        mock_handler, _, _, _ = self._run_deploy(
            pre_hooks=[PreDeploymentHookScript(script="scripts/opt.py", required=False)],
            subprocess_side_effect=failed_exc,
        )
        mock_handler.deploy_to_k8s.assert_called_once()

    def test_skip_build_runs_only_non_build_required_pre_hooks(self):
        """Test that --skip-build skips build_required=True pre-hooks but runs build_required=False ones."""
        _, mock_build_push, _, mock_run = self._run_deploy(
            pre_hooks=[
                PreDeploymentHookScript(script="scripts/copy_image.py", build_required=True),
                PreDeploymentHookScript(script="scripts/always_run.py", build_required=False),
            ],
            skip_build=True,
        )
        mock_build_push.assert_not_called()
        mock_run.assert_called_once()
        assert mock_run.call_args[0][0][1] == "scripts/always_run.py"

    def test_post_deployment_hooks_run_after_deploy_with_template_vars(self):
        """Test that post-deployment hooks run after check_deployment with full runtime template vars."""
        call_order: list[str] = []
        config = load_config("dev", path="tests/config/.config_user_code_deployments.yaml")
        config.hooks.post_deployment = [
            HookScript(
                script="scripts/notify.py",
                args=["--deployment", "{{ deployment_name }}", "--image", "{{ full_image }}"],
            ),
        ]

        mock_handler = MagicMock()
        mock_handler.config = config
        mock_handler.acquire_semaphore.return_value = True
        mock_handler._check_deployment_exists.return_value = False
        mock_handler.deploy_to_k8s.side_effect = lambda **_: call_order.append("deploy_to_k8s")
        mock_handler.release_semaphore.side_effect = lambda: call_order.append("release_semaphore")
        mock_pod = MagicMock()

        def fake_check(_name: str) -> None:
            call_order.append("check_deployment")

        def fake_subprocess_run(cmd: list[str], **_kwargs: object) -> MagicMock:
            call_order.append(f"hook:{cmd[1]}")
            return MagicMock(stdout="", stderr="", returncode=0)

        with (
            patch.object(cli, "config", config, create=True),
            patch.object(cli, "handler", mock_handler, create=True),
            patch.object(cli, "gen_tag", return_value="1.11.16-0"),
            patch.object(cli, "build_push_container"),
            patch.object(cli, "_wait_for_code_pods", return_value=[mock_pod]),
            patch.object(cli, "check_deployment", side_effect=fake_check),
            patch.object(cli.time, "sleep"),
            patch(
                "dagster_uc.manage_user_code_deployments.subprocess.run",
                side_effect=fake_subprocess_run,
            ) as mock_run,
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

        assert call_order == [
            "deploy_to_k8s",
            "release_semaphore",
            "check_deployment",
            "hook:scripts/notify.py",
        ]
        cmd = mock_run.call_args[0][0]
        assert cmd == [
            sys.executable,
            "scripts/notify.py",
            "--deployment",
            "my-deploy",
            "--image",
            "dagster-uc.dev.acr.io/example/my-deploy:1.11.16-0",
        ]

    def test_post_deployment_hook_failure_does_not_fail_deploy_by_default(self):
        """Test that a failing post-deployment hook does not raise by default (required=False)."""
        failed_exc = subprocess.CalledProcessError(
            returncode=1,
            cmd=["python", "scripts/notify.py"],
        )
        mock_handler, _, mock_check, mock_run = self._run_deploy(
            post_hooks=[HookScript(script="scripts/notify.py")],
            skip_build=True,
            subprocess_side_effect=failed_exc,
        )
        mock_handler.deploy_to_k8s.assert_called_once()
        mock_check.assert_called_once_with("my-deploy")
        mock_run.assert_called_once()
