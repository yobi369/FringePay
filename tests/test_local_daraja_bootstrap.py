import os
import stat
import subprocess
from pathlib import Path


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o700)


def test_local_bootstrap_starts_in_sandbox_and_keeps_secrets_private(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    source = Path(__file__).parents[1] / "scripts" / "setup-local-daraja-sandbox.sh"
    script = scripts / source.name
    script.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")

    mock_bin = tmp_path / "bin"
    mock_bin.mkdir()
    docker_marker = tmp_path / "docker-calls"
    _write_executable(
        mock_bin / "docker",
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$DOCKER_MARKER"\n',
    )
    _write_executable(mock_bin / "curl", "#!/bin/sh\nexit 0\n")

    environment = os.environ.copy()
    environment["PATH"] = f"{mock_bin}{os.pathsep}{environment['PATH']}"
    environment["DOCKER_MARKER"] = str(docker_marker)
    result = subprocess.run(
        ["bash", str(script)],
        input="sandbox-consumer-key\nsandbox-consumer-secret\n174379\nsandbox-passkey\n",
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    env_file = project / ".env"
    assert env_file.exists()
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    settings = env_file.read_text(encoding="utf-8")
    assert "FRINGEPAY_DEFAULT_PROVIDER=sandbox\n" in settings
    assert "FRINGEPAY_DARAJA_CALLBACK_URL=\n" in settings
    assert "FRINGEPAY_DARAJA_ENVIRONMENT=sandbox\n" in settings
    assert "sandbox-consumer-key" not in result.stdout
    assert "sandbox-consumer-secret" not in result.stdout
    assert "sandbox-passkey" not in result.stdout
    assert "compose up --build -d" in docker_marker.read_text(encoding="utf-8")
    assert "FRINGEPAY_DEFAULT_PROVIDER=daraja" in result.stdout


def test_local_bootstrap_refuses_existing_dangling_env_symlink(tmp_path: Path) -> None:
    project = tmp_path / "project"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    source = Path(__file__).parents[1] / "scripts" / "setup-local-daraja-sandbox.sh"
    script = scripts / source.name
    script.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    (project / ".env").symlink_to(tmp_path / "missing-target")

    mock_bin = tmp_path / "bin"
    mock_bin.mkdir()
    _write_executable(mock_bin / "docker", "#!/bin/sh\nexit 0\n")
    environment = os.environ.copy()
    environment["PATH"] = f"{mock_bin}{os.pathsep}{environment['PATH']}"

    result = subprocess.run(
        ["bash", str(script)],
        input="",
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )

    assert result.returncode != 0
    assert ".env already exists" in result.stderr
    assert (project / ".env").is_symlink()
