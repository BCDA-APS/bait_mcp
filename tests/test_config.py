from bait_mcp.config import apply_qserver_args, deep_merge, load_config
from bait_mcp.mcp_server import build_parser


def test_deep_merge_nested_override_leaves_base_untouched():
    base = {"a": {"x": 1, "y": 2}, "b": 3}
    over = {"a": {"y": 20}, "c": 4}
    merged = deep_merge(base, over)
    assert merged == {"a": {"x": 1, "y": 20}, "b": 3, "c": 4}
    assert base == {"a": {"x": 1, "y": 2}, "b": 3}


def test_load_config_defaults():
    cfg = load_config(None)
    assert cfg["mcp"]["host"] == "127.0.0.1"
    assert cfg["qserver"]["zmq_control_addr"] == "tcp://localhost:60615"
    assert cfg["qserver"]["user_group"] == "primary"


def test_load_config_yaml_override_preserves_siblings(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text("qserver:\n  user_group: root\n")
    cfg = load_config(str(path))
    assert cfg["qserver"]["user_group"] == "root"
    # deep-merge keeps unspecified sibling defaults
    assert cfg["qserver"]["user"] == "bait_mcp"


def _server_config(argv):
    args = build_parser().parse_args(argv)
    return apply_qserver_args(load_config(args.config), args)


def test_qserver_flag_beats_yaml_and_yaml_beats_default(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text("qserver:\n  user: from_yaml\n  user_group: from_yaml\n")
    cfg = _server_config(["--config", str(path), "--user-group", "from_flag"])
    assert cfg["qserver"]["user_group"] == "from_flag"  # flag beats YAML
    assert cfg["qserver"]["user"] == "from_yaml"  # YAML beats default
    assert cfg["qserver"]["zmq_control_addr"] == "tcp://localhost:60615"  # default kept


def test_qserver_flags_alone_need_no_config_file():
    cfg = _server_config(["--zmq-control-addr", "tcp://host:1", "--user", "usaxs"])
    assert cfg["qserver"]["zmq_control_addr"] == "tcp://host:1"
    assert cfg["qserver"]["user"] == "usaxs"
    assert cfg["qserver"]["user_group"] == "primary"
