"""Install SQL Memory into a trusted project and verify a correction in isolation."""

import argparse
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
SKILL = Path(__file__).resolve().parents[1]
NAME = "sql-memory-v11"
HOSTS = {"codex": ".agents", "claude": ".claude"}


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def verify(folder):
    """Check all distributed files, including imports that could shadow modules."""
    manifest = folder / "SHA256SUMS"
    require(manifest.is_file() and not manifest.is_symlink(), "Missing or unsafe manifest")
    files = {}
    for line in manifest.read_text(encoding="utf-8").splitlines():
        checksum, name = line.split("  ", 1)
        path = Path(name)
        require(
            not path.is_absolute() and ".." not in path.parts and name not in files,
            "Invalid manifest path",
        )
        files[name] = checksum
    actual = {}
    for path in folder.rglob("*"):
        require(not path.is_symlink(), "Refusing a symlink inside the skill")
        if path.is_dir() or path == manifest or path.name == ".DS_Store":
            continue
        require(path.is_file(), "Unexpected file type inside the skill")
        actual[path.relative_to(folder).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    require(
        files == actual and "SKILL.md" in files, "Skill differs from its manifest. No overwrite."
    )
    return files


def python312():
    cached = (
        Path.home()
        / ".cache/codex-runtimes/codex-primary-runtime/dependencies/python/bin/python3.12"
    )
    for exe in (sys.executable, shutil.which("python3.12"), cached):
        if exe and Path(exe).is_file():
            check = subprocess.run(
                [str(exe), "-I", "-c", "import sys; sys.exit(sys.version_info[:2] != (3,12))"]
            )
            if check.returncode == 0:
                return str(exe)
    raise SystemExit("Install Python 3.12 with venv support and run this command with python3.12.")


def environment(home, wheels):
    venv = home / "venv"
    python = venv / "bin/python"
    require(not venv.is_symlink() and not (venv / "bin").is_symlink(), "Unsafe environment path")
    if not venv.exists():
        subprocess.run([python312(), "-I", "-m", "venv", str(venv)], check=True)
    require(python.is_file() and (venv / "pyvenv.cfg").is_file(), "Incomplete project environment")
    # Refuse to run pip against a system interpreter or a different environment.
    subprocess.run(
        [
            str(python),
            "-I",
            "-c",
            "import sys,pathlib; sys.exit(sys.version_info[:2] != (3,12) or sys.prefix == sys.base_prefix or pathlib.Path(sys.prefix).resolve() != pathlib.Path(sys.argv[1]))",
            str(venv),
        ],
        check=True,
    )
    req = SKILL / "scripts/requirements.txt"
    check = [
        str(python),
        "-I",
        "-c",
        "import importlib.metadata as m,sys; sys.exit(any(m.version(p.split('==')[0]) != p.split('==')[1] for p in sys.argv[1:]))",
        *req.read_text().splitlines(),
    ]
    if subprocess.run(check, stderr=subprocess.DEVNULL).returncode:
        options = ["--no-index", "--find-links", str(wheels)] if wheels else []
        subprocess.run(
            [
                str(python),
                "-I",
                "-m",
                "pip",
                "--disable-pip-version-check",
                "install",
                "--no-cache-dir",
                "--only-binary=:all:",
                "--no-deps",
                *options,
                "-r",
                str(req),
            ],
            check=True,
        )
    subprocess.run(check, check=True)
    return python


def install(agent, root, wheels):
    manifest = verify(SKILL)
    parent = root / HOSTS[agent] / "skills"
    dest = parent / NAME
    for p in (parent.parent, parent, dest):
        require(not p.is_symlink(), "Refusing a symlink at the install destination")
    if dest.exists():
        require(verify(dest) == manifest, "A different release is already installed. No overwrite.")

    sys.path.insert(0, str(SKILL / "scripts"))
    from storage import private_dir

    python = environment(private_dir(root / ".sql-memory-v11"), wheels)
    parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists():
        with tempfile.TemporaryDirectory(dir=parent) as tmp:
            stage = Path(tmp) / NAME
            for name in [*manifest, "SHA256SUMS"]:
                path = stage / name
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(SKILL / name, path)
            require(verify(stage) == manifest, "Incomplete copy")
            subprocess.run(
                [str(python), "-I", "-B", str(stage / "scripts/self_test.py")], check=True
            )
            stage.rename(dest)
    else:
        subprocess.run([str(python), "-I", "-B", str(dest / "scripts/self_test.py")], check=True)
    # Check the installed launcher without printing any existing schema or data.
    subprocess.run(
        ["sh", str(dest / "scripts/run.sh"), "status"],
        cwd=root,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    print("Installed and verified:", dest)
    print("Invoke:", ("$" if agent == "codex" else "/") + NAME)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("agent", choices=HOSTS)
    parser.add_argument("--project", type=Path, default=Path.cwd(), help="Trusted project root")
    parser.add_argument(
        "--wheels", type=Path, help="Local wheel directory for offline installation"
    )
    args = parser.parse_args()
    require(sys.platform in ("darwin", "linux"), "Use macOS or Linux, including WSL.")
    project = args.project.expanduser().resolve(strict=True)
    require(
        project.is_dir() and project not in (Path.home().resolve(), Path("/")),
        "Choose a project directory, not your home or filesystem root.",
    )
    try:
        install(
            args.agent,
            project,
            args.wheels.expanduser().resolve(strict=True) if args.wheels else None,
        )
    except subprocess.CalledProcessError:
        raise SystemExit(
            "Setup failed. Check Python 3.12, venv, wheel access and project permissions."
        ) from None
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from None
