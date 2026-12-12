import asyncio
import json
import os

from app.codex_runner import CodexRunner, parse_line
from app.logstore import TaskLog, read_log


def task(**over):
    t = dict(worktree="/wt/x", prompt="do it -- --dangerously-bypass-approvals-and-sandbox", model="",
             reasoning_effort="default", auto_approval=1, service_tier="default", model_verbosity="low",
             web_search_enabled=0, sandbox="workspace-write", writable_dirs="", feature_flags="")
    t.update(over)
    return t


def configs(cmd):
    """The `-c key=value` pairs of a command, as a dict."""
    return {cmd[i + 1].split("=", 1)[0]: cmd[i + 1].split("=", 1)[1] for i, a in enumerate(cmd) if a == "-c"}


def test_default_command_is_standard_low_verbosity_no_web_search():
    cmd = CodexRunner("codex").build_command(task())
    assert cmd[:6] == ["codex", "exec", "--json", "-C", "/wt/x", "--approve-for-me"]
    assert cmd[-1] == "-"
    assert configs(cmd) == {"service_tier": '"default"', "model_verbosity": '"low"', "web_search": '"disabled"'}
    assert "-s" not in cmd and "--model" not in cmd  # the sandbox comes with --approve-for-me; model: Codex default


def test_web_search_mode_wins_and_old_tasks_fall_back_to_the_flag():
    assert configs(CodexRunner("codex").build_command(task(web_search_mode="cached", web_search_enabled=1)))["web_search"] == '"cached"'
    assert configs(CodexRunner("codex").build_command(task(web_search_mode="", web_search_enabled=1)))["web_search"] == '"live"'
    assert configs(CodexRunner("codex").build_command(task(web_search_mode="", web_search_enabled=0)))["web_search"] == '"disabled"'


def test_network_access_flag_only_for_workspace_write():
    on = configs(CodexRunner("codex").build_command(task(network_access=1)))
    assert on["sandbox_workspace_write.network_access"] == "true"
    for t in (task(network_access=0), task(), task(sandbox="read-only", network_access=1)):
        assert "sandbox_workspace_write.network_access" not in configs(CodexRunner("codex").build_command(t))


def test_prompt_never_in_argv_and_no_dangerous_flag():
    for t in (task(), task(auto_approval=0), task(model="m", reasoning_effort="high"),
              task(sandbox="read-only"), task(web_search_enabled=1)):
        cmd = CodexRunner().build_command(t)
        assert not any("dangerously" in a for a in cmd)
        assert t["prompt"] not in cmd
        assert cmd[-1] == "-"  # prompt is read from stdin


def test_resume_command_keeps_options_and_continues_the_thread():
    t = task(model="gpt-x", reasoning_effort="high")
    fresh = CodexRunner("codex").build_command(t)
    resumed = CodexRunner("codex").build_command(t, "01a0f766-f849-7ef2-92a5-a6d01e361b64")
    # same options in front, then `resume <thread> -` (the order verified against codex-cli 0.159.2)
    schema_pos = fresh.index("--output-schema")
    without_schema = fresh[:schema_pos] + fresh[schema_pos + 2:]
    assert resumed == without_schema[:-1] + ["resume", "01a0f766-f849-7ef2-92a5-a6d01e361b64", "-"]
    assert resumed[:5] == ["codex", "exec", "--json", "-C", "/wt/x"]
    assert t["prompt"] not in resumed


def test_never_passes_daemon_flags():
    for resume in (None, "tid"):
        assert not any("daemon" in a for a in CodexRunner().build_command(task(), resume))


def test_auto_approval_off_omits_flag_but_keeps_the_sandbox():
    cmd = CodexRunner().build_command(task(auto_approval=0))
    assert "--approve-for-me" not in cmd
    assert cmd[cmd.index("-s") + 1] == "workspace-write"
    ro = CodexRunner().build_command(task(sandbox="read-only"))  # a read-only task is not widened by auto approval
    assert "--approve-for-me" not in ro and ro[ro.index("-s") + 1] == "read-only"


def test_model_and_effort():
    cmd = CodexRunner().build_command(task(model="gpt-x", reasoning_effort="high"))
    assert cmd[cmd.index("--model") + 1] == "gpt-x"
    assert configs(cmd)["model_reasoning_effort"] == '"high"'
    assert "model_reasoning_effort" not in configs(CodexRunner().build_command(task()))  # "default" passes nothing


def test_fast_tier_and_web_search_only_when_asked():
    cmd = CodexRunner().build_command(task(service_tier="priority", web_search_enabled=1, model_verbosity="high"))
    assert configs(cmd) == {"service_tier": '"priority"', "model_verbosity": '"high"', "web_search": '"live"'}


def test_writable_dirs_and_feature_flags():
    cfg = configs(CodexRunner().build_command(task(writable_dirs="/a\n/b c", feature_flags="foo, bar")))
    assert cfg["sandbox_workspace_write.writable_roots"] == '["/a", "/b c"]'
    assert cfg["features.foo"] == "true" and cfg["features.bar"] == "true"


def test_common_instructions_go_to_a_new_session_only():
    runner = CodexRunner()
    runner.instructions = "Avoid dumping entire large files."
    assert configs(runner.build_command(task()))["developer_instructions"] == '"Avoid dumping entire large files."'
    assert "developer_instructions" not in configs(runner.build_command(task(), "tid"))  # the thread already has them


def test_api_keys_are_not_passed_to_codex(monkeypatch):
    from app.appserver import subscription_env
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("CODEX_API_KEY", "sk-test2")
    env = subscription_env(True)
    assert "OPENAI_API_KEY" not in env and "CODEX_API_KEY" not in env
    assert subscription_env(False)["OPENAI_API_KEY"] == "sk-test"  # only an explicit opt-out keeps them


def test_build_environment_is_scalar_for_exec_and_nested_for_threads():
    from app.codex_runner import nested, task_config
    runtime = task(build_env={"CARGO_INCREMENTAL": "0", "TMPDIR": "/managed/tmp/task with spaces"},
                   build_writable_roots=["/managed/cache", "/managed/tmp/task with spaces"],
                   writable_dirs="/custom\n/managed/cache")
    cli = configs(CodexRunner().build_command(runtime))
    assert json.loads(cli["shell_environment_policy.set.CARGO_INCREMENTAL"]) == "0"
    assert json.loads(cli["shell_environment_policy.set.TMPDIR"]) == "/managed/tmp/task with spaces"
    thread = nested(task_config(runtime))
    assert thread["shell_environment_policy"]["set"] == runtime["build_env"]
    assert thread["sandbox_workspace_write"]["writable_roots"] == [
        "/custom", "/managed/cache", "/managed/tmp/task with spaces"]
    resumed = configs(CodexRunner().build_command(runtime, "thread-1"))
    assert resumed == cli


def test_read_only_task_does_not_gain_build_cache_writes():
    from app.codex_runner import task_config
    config = task_config(task(sandbox="read-only", build_env={"TMPDIR": "/managed/tmp"},
                              build_writable_roots=["/managed/cache"]))
    assert not any(key.startswith("shell_environment_policy") for key in config)
    assert "sandbox_workspace_write.writable_roots" not in config


def test_spawn_merges_build_environment_without_changing_ssh_or_subscription_rules(monkeypatch):
    captured = {}
    marker = object()

    async def capture(*args, **kwargs):
        captured.update(args=args, **kwargs)
        return marker

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    monkeypatch.setenv("SSH_AUTH_SOCK", "/user/agent.sock")
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-reach-child")
    monkeypatch.setenv("CARGO_TARGET_DIR", "/user/target")
    runtime = task(build_env={"TMPDIR": "/managed/tmp/task", "CARGO_INCREMENTAL": "0",
                              "CODEX_API_KEY": "also-remove-this"})
    assert asyncio.run(CodexRunner().spawn(runtime, "thread-1")) is marker
    child = captured["env"]
    assert child["SSH_AUTH_SOCK"] == "/user/agent.sock"
    assert child["CARGO_TARGET_DIR"] == "/user/target"
    assert child["TMPDIR"] == "/managed/tmp/task" and child["CARGO_INCREMENTAL"] == "0"
    assert "OPENAI_API_KEY" not in child and "CODEX_API_KEY" not in child
    assert not any("also-remove-this" in arg for arg in captured["args"])
    assert os.environ["OPENAI_API_KEY"] == "must-not-reach-child"


def test_image_probe_uses_managed_temporary_directory(tmp_path, monkeypatch):
    runner = CodexRunner()
    runner.temporary_dir = tmp_path / "probes"
    runner.temporary_dir.mkdir()
    observed = []

    class Process:
        returncode = 0

        async def communicate(self):
            return b"--image", b""

    async def capture(*args, **kwargs):
        observed.extend(runner.temporary_dir.iterdir())
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    asyncio.run(runner.check_image_support("exec"))
    assert len(observed) == 1 and observed[0].parent == runner.temporary_dir
    assert not list(runner.temporary_dir.iterdir())


def test_parse_agent_message():
    line = json.dumps({"type": "item.completed", "item": {"id": "i", "type": "agent_message", "text": "hi there"}})
    p = parse_line(line + "\n")
    assert p["type"] == "item.completed/agent_message" and p["message"] == "hi there"
    assert p["event"]["item"]["text"] == "hi there"


def test_parse_command_execution():
    line = json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "ls",
                       "aggregated_output": "a\nb\n", "exit_code": 0, "status": "completed"}})
    p = parse_line(line)
    assert p["message"].startswith("$ ls") and "(exit 0)" in p["message"] and "a\nb" in p["message"]


def test_parse_other_events():
    assert parse_line('{"type":"thread.started","thread_id":"abc"}')["message"] == "thread abc"
    assert "input_tokens=5" in parse_line('{"type":"turn.completed","usage":{"input_tokens":5}}')["message"]
    assert parse_line('{"type":"turn.failed","error":{"message":"boom"}}')["message"] == "boom"
    assert parse_line('{"type":"error","message":"bad"}')["message"] == "bad"
    assert parse_line('{"type":"turn.started"}')["message"] == ""


def test_unparseable_lines_are_kept_raw():
    for line in ("plain text\n", "{not json}\n", "[1, 2]\n", '"str"\n', "\n", '{"truncated": '):
        p = parse_line(line)
        assert p["type"] == "raw" and p["event"] is None
        assert p["message"] == line.rstrip("\n")


def test_long_message_is_clipped_but_event_kept_whole():
    big = "x" * 10000
    p = parse_line(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": big}}))
    assert len(p["message"]) < 2100 and "+8000 chars" in p["message"]
    assert p["event"]["item"]["text"] == big


def test_task_log_roundtrip_and_offsets(tmp_path):
    path = tmp_path / "t.jsonl"
    log = TaskLog(path)
    log.add_system("hello")
    log.add_stdout('{"type":"turn.started"}\n')
    log.add_stdout("not json\n")
    log.add_stderr("oops\n")
    entries, off = read_log(path, 0)
    assert [(e["stream"], e["type"]) for e in entries] == [
        ("system", "system"), ("stdout", "turn.started"), ("stdout", "raw"), ("stderr", "stderr")]
    assert entries[2]["message"] == "not json" and entries[1]["event"] == {"type": "turn.started"}
    assert read_log(path, off) == ([], off)  # nothing new
    log.add_system("later")
    more, off2 = read_log(path, off)
    assert [e["message"] for e in more] == ["later"] and off2 > off
    log.close()


def test_read_log_ignores_partial_trailing_line(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_text('{"ts":"","stream":"system","type":"system","message":"a","event":null}\n{"ts":"","str')
    entries, off = read_log(path, 0)
    assert len(entries) == 1 and off == path.read_text().index("\n") + 1
    assert read_log(tmp_path / "missing.jsonl", 0) == ([], 0)
