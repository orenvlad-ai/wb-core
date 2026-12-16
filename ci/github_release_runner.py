#!/usr/bin/env python3
"""Trusted-main release entrypoint with held formula claim bootstrap."""
from pathlib import Path
import sys
import subprocess
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps import github_release_runner as runner
from ci.held_formula_deploy_claim import remote_shell
from ci.runtime_readiness import wait_for_startup


def prepare_deploy_ownership(operation):
    from apps import registry_upload_http_entrypoint_hosted_runtime as hosted
    with tempfile.TemporaryDirectory(prefix='wb-core-premerge-') as directory:
        runner.configure_ssh(Path(directory))
        target = hosted.load_hosted_runtime_target(hosted.resolve_target_file())
        def request(*, readback_only):
            command = remote_shell(app_dir=target.target_dir,
                runtime_dir=target.runtime_env['REGISTRY_UPLOAD_RUNTIME_DIR'],
                env_file=target.environment_file, operation=operation, readback_only=readback_only)
            subprocess.run(hosted._remote_shell_command(target, command), timeout=120, check=True)

        try:
            request(readback_only=False)
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
            if isinstance(exc, subprocess.CalledProcessError) and exc.returncode != 255:
                raise
            request(readback_only=True)


def main():
    original_prepare = runner.prepare_deploy_ownership
    canonical_readback = runner.runtime_readback

    def prepare(operation):
        prepare_deploy_ownership(operation)

        def readback(target, merge):
            wait_for_startup(target, merge, operation)
            canonical_readback(target, merge)

        runner.runtime_readback = readback

    runner.prepare_deploy_ownership = prepare
    try:
        return runner.main()
    finally:
        runner.prepare_deploy_ownership = original_prepare
        runner.runtime_readback = canonical_readback


if __name__ == '__main__':
    raise SystemExit(main())
