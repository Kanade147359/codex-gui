import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.build_environment import BuildEnvironment, C_COMPILERS, GIB, RUST_WRAPPERS
from app.config import Settings


@pytest.fixture
def build_setup(tmp_path_factory, monkeypatch):
    base = tmp_path_factory.mktemp("be")
    binaries = base / "bin"
    binaries.mkdir()
    for name in list(os.environ):
        if name.startswith(("SCCACHE_", "CCACHE_", "CARGO_PROFILE_")) or name in (
                *RUST_WRAPPERS, *C_COMPILERS, "CARGO_INCREMENTAL", "CARGO_BUILD_INCREMENTAL"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", str(binaries))
    monkeypatch.setenv("CARGO_HOME", str(base / "cargo"))
    settings = Settings(home=base / "home")
    settings.build_cache_enabled = True
    settings.build_cache_max_gib = 20
    return base, binaries, settings


def executable(path, source):
    path.write_text(f"#!{sys.executable}\n" + source)
    path.chmod(0o755)
    return str(path)


def rust_cache(binaries, version="0.20.0"):
    return executable(binaries / "sccache", f"print('sccache {version}')\n")


def native_cache(binaries):
    executable(binaries / "ccache", "import json, os, sys\n"
               "print(json.dumps({'compiler': os.path.basename(sys.argv[0]), 'args': sys.argv[1:], "
               "'cache': os.environ.get('CCACHE_DIR')}))\n")
    for name in ("gcc", "g++", "cc", "clang-18", "clang++-18", "aarch64-linux-gnu-gcc", "gcc-ar"):
        executable(binaries / name, "print('uncached compiler')\n")


def task(base, task_id="task-a", **overrides):
    worktree = base / "worktrees" / task_id
    worktree.mkdir(parents=True, exist_ok=True)
    return dict(id=task_id, worktree=str(worktree), sandbox="workspace-write", **overrides)


def test_missing_tools_fall_back_without_relocating_outputs(build_setup):
    base, _, settings = build_setup
    build = BuildEnvironment(settings)
    status = build.status()
    assert not settings.home.exists()  # status is read-only
    assert status["sccache"]["reason"] == status["ccache"]["reason"] == "not_installed"
    original = task(base)
    prepared = build.prepare(original)
    assert "build_env" not in original
    assert prepared["build_env"]["CARGO_INCREMENTAL"] == "0"
    assert "CARGO_TARGET_DIR" not in prepared["build_env"]
    assert "KBUILD_OUTPUT" not in prepared["build_env"]
    temporary = build.tmp_root / original["id"]
    assert prepared["build_writable_roots"] == [str(temporary)]
    assert all(prepared["build_env"][name] == str(temporary) for name in ("TMPDIR", "TMP", "TEMP"))
    assert not build.root.exists()


def test_owned_tmp_is_stable_and_can_be_recreated_after_gc(build_setup):
    base, _, settings = build_setup
    build = BuildEnvironment(settings)
    original = task(base)
    first = build.prepare(original)
    path = Path(first["build_env"]["TMPDIR"])
    marker = build.owner_root / "task-a.json"
    record = json.loads(marker.read_text())
    proof, = path.iterdir()
    token = proof.name.removeprefix(".codex-gui-owner-")
    assert proof.name == ".codex-gui-owner-" + token and len(bytes.fromhex(token)) == 16
    assert proof.read_bytes() == b""
    assert record == dict(version=2, generation=token, task_id="task-a", worktree=original["worktree"], path=str(path),
                          device=path.stat().st_dev, inode=path.stat().st_ino)
    (path / "keep").write_text("running task output")
    assert build.prepare(original)["build_env"] == first["build_env"]
    assert (path / "keep").read_text() == "running task output"
    (path / "keep").unlink()
    proof.unlink()
    path.rmdir()  # The collector may delete the payload while retaining the ownership record.
    build.prepare(original)
    assert json.loads(marker.read_text())["inode"] == path.stat().st_ino
    assert json.loads(marker.read_text())["generation"] != token
    assert str(build.owner_root) not in first["build_writable_roots"]


@pytest.mark.parametrize("stage", ["json", "publish"])
def test_scratch_publication_failure_allows_retry(build_setup, monkeypatch, stage):
    base, _, settings = build_setup
    build = BuildEnvironment(settings)
    original = task(base)
    path = build.tmp_root / original["id"]
    def fail(*args, **kwargs):
        raise OSError("temporary failure")
    with monkeypatch.context() as patch:
        if stage == "json":
            patch.setattr(json, "dump", fail)
        else:
            patch.setattr(os, "replace", fail)
        with pytest.raises(OSError, match="temporary failure"):
            build._task_tmp(original)
    assert not path.exists()
    assert build._task_tmp(original) == path and path.is_dir()
    assert build._task_tmp(original) == path


def test_unregistered_or_replaced_tmp_is_not_adopted(build_setup):
    base, _, settings = build_setup
    build = BuildEnvironment(settings)
    original = task(base)
    path = build.tmp_root / original["id"]
    path.mkdir(parents=True)
    (path / "foreign").write_text("keep me")
    with pytest.raises(ValueError, match="ownership"):
        build.prepare(original)
    assert (path / "foreign").read_text() == "keep me"
    path.rename(path.with_name("foreign"))
    build.prepare(original)
    marker = build.owner_root / "task-a.json"
    record = json.loads(marker.read_text())
    record["inode"] += 1
    marker.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="ownership"):
        build.prepare(original)


def test_owned_tmp_record_cannot_be_reused_for_a_different_worktree(build_setup):
    base, _, settings = build_setup
    build = BuildEnvironment(settings)
    original = task(base)
    build.prepare(original)
    with pytest.raises(ValueError, match="does not match"):
        build.prepare({**original, "worktree": str(base / "another-worktree")})


@pytest.mark.parametrize("task_id", ["..", ".", "../../escape", "/absolute", "bad\nname", "bad name"])
def test_task_id_cannot_escape_owned_tmp(build_setup, task_id):
    base, _, settings = build_setup
    with pytest.raises(ValueError, match="task id"):
        BuildEnvironment(settings).prepare({**task(base), "id": task_id})
    assert not settings.home.exists()


def test_tmp_symlink_is_not_followed(build_setup):
    base, _, settings = build_setup
    build = BuildEnvironment(settings)
    original = task(base)
    build.tmp_root.mkdir(parents=True)
    foreign = base / "foreign"
    foreign.mkdir()
    (build.tmp_root / original["id"]).symlink_to(foreign, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        build.prepare(original)
    assert not list(foreign.iterdir())


def test_readonly_tasks_get_no_new_environment_or_permissions(build_setup):
    base, _, settings = build_setup
    build = BuildEnvironment(settings)
    original = task(base)
    for current in ({**original, "sandbox": "read-only"}, {**original, "sandbox": "danger-full-access"}):
        result = build.prepare(current)
        assert not result["build_env"] and not result["build_writable_roots"]
    assert not settings.home.exists()


def test_disabled_compiler_cache_still_manages_task_temporary_files(build_setup):
    base, binaries, settings = build_setup
    rust_cache(binaries)
    native_cache(binaries)
    settings.build_cache_enabled = False
    build = BuildEnvironment(settings)
    result = build.prepare(task(base))
    assert set(result["build_env"]) == {"TMPDIR", "TMP", "TEMP"}
    assert result["build_writable_roots"] == [str(build.tmp_root / "task-a")]
    assert (build.owner_root / "task-a.json").is_file()
    assert not build.root.exists()


def test_sccache_is_shared_but_compile_stays_in_the_client(build_setup):
    base, binaries, settings = build_setup
    binary = rust_cache(binaries)
    build = BuildEnvironment(settings)
    first = build.prepare(task(base))
    second = build.prepare(task(base, "task-b"))
    left, right = first["build_env"], second["build_env"]
    assert left["RUSTC_WRAPPER"] == binary
    assert left["SCCACHE_CLIENT_SIDE"] == "1"
    assert left["SCCACHE_CACHE_SIZE"] == "20G"
    assert left["SCCACHE_SERVER_UDS"] == right["SCCACHE_SERVER_UDS"]
    assert left["SCCACHE_DIR"] == right["SCCACHE_DIR"]
    assert left["TMPDIR"] != right["TMPDIR"]
    assert "CARGO_TARGET_DIR" not in left
    assert str(build.root) not in first["build_writable_roots"]
    assert str(build.owner_root) not in first["build_writable_roots"]
    assert Path(left["SCCACHE_CONF"]).parent == build.root
    assert build.status()["sccache"]["max_bytes"] == 20 * GIB


@pytest.mark.parametrize("version", ["0.16.0", "0.19.0", "0.20.0-alpha", "unknown"])
def test_sccache_without_verified_safe_client_side_mode_is_skipped(build_setup, version):
    base, binaries, settings = build_setup
    rust_cache(binaries, version)
    build = BuildEnvironment(settings)
    prepared = build.prepare(task(base))
    assert "RUSTC_WRAPPER" not in prepared["build_env"]
    assert build.status()["sccache"]["reason"] == "requires_sccache_0.20_client_side"
    assert prepared["build_env"]["CARGO_INCREMENTAL"] == "0"


@pytest.mark.parametrize("name", RUST_WRAPPERS)
@pytest.mark.parametrize("value", ["", "/custom/wrapper"])
def test_explicit_rust_wrappers_are_respected_including_empty_values(build_setup, monkeypatch, name, value):
    base, binaries, settings = build_setup
    rust_cache(binaries)
    monkeypatch.setenv(name, value)
    monkeypatch.setenv("CARGO_INCREMENTAL", "1")
    build = BuildEnvironment(settings)
    prepared = build.prepare(task(base))
    assert "RUSTC_WRAPPER" not in prepared["build_env"]
    assert "CARGO_INCREMENTAL" not in prepared["build_env"]
    assert build.status()["sccache"]["reason"] == "user_configured"
    assert os.environ[name] == value


@pytest.mark.parametrize("text", ['[build]\nrustc-wrapper = "existing-wrapper"\n',
                                  'build = { rustc-wrapper = "existing-wrapper" }\n'])
@pytest.mark.parametrize("python310", [False, True])
def test_cargo_project_wrapper_is_not_overridden(build_setup, monkeypatch, text, python310):
    base, binaries, settings = build_setup
    rust_cache(binaries)
    original = task(base)
    cargo = Path(original["worktree"]) / ".cargo"
    cargo.mkdir()
    (cargo / "config.toml").write_text(text)
    if python310:
        monkeypatch.setattr("app.build_environment.tomllib", None)
    result = BuildEnvironment(settings).prepare(original)
    assert "RUSTC_WRAPPER" not in result["build_env"]
    assert "Managed Rust compiler cache: user_cargo_wrapper" in result["build_environment_notes"]


@pytest.mark.parametrize("name,value", [("CARGO_INCREMENTAL", "1"), ("CARGO_BUILD_INCREMENTAL", "true"),
                                        ("CARGO_PROFILE_DEV_INCREMENTAL", "true")])
def test_explicit_incremental_builds_do_not_get_an_incompatible_sccache_wrapper(build_setup, monkeypatch, name, value):
    base, binaries, settings = build_setup
    rust_cache(binaries)
    monkeypatch.setenv(name, value)
    build = BuildEnvironment(settings)
    result = build.prepare(task(base))
    assert "RUSTC_WRAPPER" not in result["build_env"]
    assert "CARGO_INCREMENTAL" not in result["build_env"]
    assert build.status()["sccache"]["reason"] == "user_incremental_configuration"


def test_ccache_shims_cover_cross_compilers_without_changing_compiler_arguments(build_setup, monkeypatch):
    base, binaries, settings = build_setup
    native_cache(binaries)
    monkeypatch.setenv("CC", "clang-18")
    build = BuildEnvironment(settings)
    result = build.prepare(task(base))
    env = {**os.environ, **result["build_env"]}
    compile_result = subprocess.run(["aarch64-linux-gnu-gcc", "-c", "file with spaces.c"],
                                    env=env, capture_output=True, text=True, check=True)
    invocation = json.loads(compile_result.stdout)
    assert invocation == {"compiler": "aarch64-linux-gnu-gcc", "args": ["-c", "file with spaces.c"],
                          "cache": str(build.root / "ccache")}
    shims = Path(env["PATH"].split(os.pathsep)[0])
    assert not (shims / "gcc-ar").exists()
    assert (shims / "clang++-18").is_symlink()
    assert str(shims) not in result["build_writable_roots"]
    assert str(build.shim_root) not in result["build_writable_roots"]
    assert env["CC"] == "clang-18" and "CC" not in result["build_env"]
    assert env["CCACHE_MAXSIZE"] == "20GiB"
    assert env["PATH"].endswith(os.pathsep + str(binaries))


def test_ccache_shims_track_compiler_set(build_setup):
    base, binaries, settings = build_setup
    native_cache(binaries)
    build = BuildEnvironment(settings)
    def shims(tid):
        return Path(build.prepare(task(base, tid))["build_env"]["PATH"].split(os.pathsep)[0])
    original = shims("one")
    (binaries / "clang-18").rename(base / "removed")
    reduced = shims("two")
    assert not (reduced / "clang-18").exists() and (reduced / "gcc").is_symlink()
    assert (original / "clang-18").is_symlink()
    (base / "removed").rename(binaries / "clang-18")
    assert shims("three") == original


def test_relocated_ccache_gets_new_shims_without_breaking_old_tasks(build_setup, monkeypatch):
    base, binaries, settings = build_setup
    native_cache(binaries)
    build = BuildEnvironment(settings)
    first = build.prepare(task(base))
    first_shim = Path(first["build_env"]["PATH"].split(os.pathsep)[0]) / "gcc"
    second_bin = base / "new-bin"
    second_bin.mkdir()
    native_cache(second_bin)
    monkeypatch.setenv("PATH", str(second_bin))
    second = build.prepare(task(base, "task-b"))
    second_shim = Path(second["build_env"]["PATH"].split(os.pathsep)[0]) / "gcc"
    assert first_shim != second_shim
    assert first_shim.resolve() == binaries / "ccache"
    assert second_shim.resolve() == second_bin / "ccache"


@pytest.mark.parametrize("name,value", [("SCCACHE_LOG", "debug"), ("SCCACHE_DIR", "/user/cache"),
                                        ("SCCACHE_CLIENT_SIDE", "0"), ("SCCACHE_CONF", "/user/config")])
def test_user_sccache_settings_are_not_silently_combined_with_managed_mode(build_setup, monkeypatch, name, value):
    base, binaries, settings = build_setup
    rust_cache(binaries)
    monkeypatch.setenv(name, value)
    result = BuildEnvironment(settings).prepare(task(base))
    assert "RUSTC_WRAPPER" not in result["build_env"]
    assert name not in result["build_env"]


@pytest.mark.parametrize("name,value", [("CCACHE_DIR", "/user/cache"), ("CC", "ccache gcc"), ("HOSTCC", "")])
def test_user_ccache_and_compound_compiler_settings_are_preserved(build_setup, monkeypatch, name, value):
    base, binaries, settings = build_setup
    native_cache(binaries)
    monkeypatch.setenv(name, value)
    build = BuildEnvironment(settings)
    result = build.prepare(task(base))
    assert "CCACHE_DIR" not in result["build_env"] and "PATH" not in result["build_env"]
    assert build.status()["ccache"]["reason"] == "user_configured"
    assert os.environ[name] == value


def test_long_sccache_socket_path_has_an_explicit_fallback(build_setup):
    base, binaries, settings = build_setup
    rust_cache(binaries)
    settings.home = base / ("long-home-" + "x" * 100)
    build = BuildEnvironment(settings)
    result = build.prepare(task(base))
    assert "RUSTC_WRAPPER" not in result["build_env"]
    assert build.status()["sccache"]["reason"] == "managed_socket_path_too_long"


def test_managed_ancestors_must_not_be_symlinks(build_setup):
    base, _, settings = build_setup
    foreign = base / "foreign"
    foreign.mkdir()
    settings.home.symlink_to(foreign, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        BuildEnvironment(settings).prepare(task(base))
    assert not list(foreign.iterdir())


@pytest.mark.parametrize("file,text", [
    (".cargo/config.toml", "[build]\nincremental=true"),
    (".cargo/config", "build = { incremental = false }"),
    (".cargo/config.toml", '[env]\nCARGO_BUILD_INCREMENTAL="1"'),
    (".cargo/config.toml", '[env]\nCARGO_PROFILE_DEV_INCREMENTAL="true"'),
    ("Cargo.toml", "[profile.dev]\nincremental=true"),
])
@pytest.mark.parametrize("has_sccache", [False, True])
def test_cargo_incremental_config_preserved(build_setup, file, text, has_sccache):
    base, binaries, settings = build_setup
    if has_sccache:
        rust_cache(binaries)
    original = task(base)
    config = Path(original["worktree"]) / file
    config.parent.mkdir(exist_ok=True)
    config.write_text(text)
    values = BuildEnvironment(settings).prepare(original)["build_env"]
    assert "CARGO_INCREMENTAL" not in values and "RUSTC_WRAPPER" not in values


def test_relative_cargo_home_respects_incremental(build_setup, monkeypatch):
    base, _, settings = build_setup
    owner = task(base, cwd_subdir="src")
    custom = Path(owner["worktree"]) / "src/custom"
    custom.mkdir(parents=True)
    (custom / "config").write_text("build.incremental = true")
    monkeypatch.setenv("CARGO_HOME", "custom")
    assert "CARGO_INCREMENTAL" not in BuildEnvironment(settings).prepare(owner)["build_env"]


@pytest.mark.parametrize("operation", ["read", "fsync"])
def test_sccache_config_preserves_transient_io(build_setup, monkeypatch, operation):
    import errno
    _, _, settings = build_setup
    build = BuildEnvironment(settings)
    if operation == "read":
        build._sccache_config()

    def fail(*args):
        raise OSError(errno.EIO, "transient failure")

    with monkeypatch.context() as patch:
        patch.setattr(os, operation, fail)
        with pytest.raises(OSError) as error:
            build._sccache_config()
        assert error.value.errno == errno.EIO
    assert build._sccache_config().is_file()


def test_sccache_config_competing_creators_publish_complete_files(build_setup, monkeypatch):
    from app.build_environment import SCCACHE_CONFIG
    _, _, settings = build_setup
    first, second = BuildEnvironment(settings), BuildEnvironment(settings)
    actual = first.root / "sccache.toml"
    original = os.fdopen
    observations = []

    def before_write(fd, *args, **kwargs):
        if not observations:
            observations.append(actual.exists())
            assert second._sccache_config().read_bytes() == SCCACHE_CONFIG
        return original(fd, *args, **kwargs)

    monkeypatch.setattr(os, "fdopen", before_write)
    assert first._sccache_config().read_bytes() == SCCACHE_CONFIG
    assert observations == [False]
    assert list(first.root.iterdir()) == [actual]
