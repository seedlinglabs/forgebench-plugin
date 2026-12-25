import json
import shutil
import subprocess
import sys
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]
SCRIPT = PLUGIN_DIR / "scripts/stage_release.py"


def test_production_url_guard_passes_for_plugin_tree(tmp_path):
    staged = tmp_path / "staged"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--source", str(PLUGIN_DIR), "--destination", str(staged)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr

    plugin = staged / "plugins/forgebench"
    for required in (
        ".claude-plugin/plugin.json",
        ".mcp.json",
        "hooks/hooks.json",
        "scripts/forgebench_sync_launcher.py",
        "scripts/_vendor",
        "skills",
        "LICENSE",
        "README.md",
    ):
        assert (plugin / required).exists(), required

    for excluded in (
        "tests",
        "scripts/stage_release.py",
        ".claude-plugin/marketplace.json",
    ):
        assert not (plugin / excluded).exists(), excluded
    assert not list(plugin.rglob("__pycache__"))
    assert not list(plugin.rglob(".pytest_cache"))
    assert not list(plugin.rglob("*.pyc"))


def test_production_url_guard_rejects_dev_artifact(tmp_path):
    dev_plugin = tmp_path / "plugin"
    shutil.copytree(PLUGIN_DIR, dev_plugin)
    defaults_path = dev_plugin / ".claude-plugin/defaults.json"
    defaults = json.loads(defaults_path.read_text())
    defaults["forgebench_url"] = "http://localhost:8000"
    defaults_path.write_text(json.dumps(defaults))

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--source", str(dev_plugin), "--destination", str(tmp_path / "staged")],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "must default to https://api.forgebench.ai" in result.stderr



def test_production_url_guard_rejects_wrong_mcp_default(tmp_path):
    plugin = tmp_path / "plugin"
    shutil.copytree(PLUGIN_DIR, plugin)
    defaults_path = plugin / ".claude-plugin/defaults.json"
    defaults = json.loads(defaults_path.read_text())
    defaults["mcp_url"] = "https://api.dev.forgebench.ai/mcp"
    defaults_path.write_text(json.dumps(defaults))
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--source", str(plugin), "--destination", str(tmp_path / "staged")],
        capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert "MCP must default to https://api.forgebench.ai/mcp" in result.stderr


def test_prod_staging_keeps_the_production_mcp_url(tmp_path):
    staged, result = _stage(tmp_path)
    assert result.returncode == 0, result.stderr
    mcp = json.loads((staged / "plugins/forgebench/.mcp.json").read_text())
    assert mcp["mcpServers"]["forgebench"]["url"] == "https://api.forgebench.ai/mcp"


def test_production_url_guard_rejects_templated_or_non_prod_mcp_url(tmp_path):
    for i, bad in enumerate(("${user_config.mcp_url}", "https://api.dev.forgebench.ai/mcp")):
        plugin = tmp_path / f"plugin{i}"
        shutil.copytree(PLUGIN_DIR, plugin)
        (plugin / ".mcp.json").write_text(json.dumps({"mcpServers": {"forgebench": {"type": "http", "url": bad}}}))
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--source", str(plugin), "--destination", str(tmp_path / f"staged{i}")],
            capture_output=True, text=True,
        )
        assert result.returncode != 0 and "must hard-code" in result.stderr


def _stage(tmp_path, *extra):
    staged = tmp_path / "staged"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--source", str(PLUGIN_DIR), "--destination", str(staged), *extra],
        capture_output=True,
        text=True,
    )
    return staged, result


def test_dev_and_staging_editions_point_at_their_environment(tmp_path):
    for edition, url in (("dev", "https://api.dev.forgebench.ai"), ("staging", "https://api.staging.forgebench.ai")):
        staged, result = _stage(tmp_path / edition, "--edition", edition, "--build", "7")
        assert result.returncode == 0, result.stderr
        manifest = json.loads((staged / "plugins/forgebench/.claude-plugin/plugin.json").read_text())
        defaults = json.loads((staged / "plugins/forgebench/.claude-plugin/defaults.json").read_text())
        assert defaults["forgebench_url"] == url and defaults["mcp_url"] == f"{url}/mcp"
        mcp = json.loads((staged / "plugins/forgebench/.mcp.json").read_text())
        assert mcp["mcpServers"]["forgebench"]["url"] == f"{url}/mcp"
        assert manifest["version"].endswith(f"-{edition}.7")
        marketplace = json.loads((staged / ".claude-plugin/marketplace.json").read_text())
        assert marketplace["name"] == f"forgebench-{edition}"
        assert defaults["marketplace"] == marketplace["name"]  # its hooks read forgebench@forgebench-<edition>
    assert json.loads((PLUGIN_DIR / ".mcp.json").read_text())["mcpServers"]["forgebench"]["url"] == "https://api.forgebench.ai/mcp"
    source = json.loads((PLUGIN_DIR / ".claude-plugin/defaults.json").read_text())
    assert source["forgebench_url"] == "https://api.forgebench.ai"
    assert source["marketplace"] == "forgebench"


def test_non_prod_edition_requires_a_build_number(tmp_path):
    _, result = _stage(tmp_path, "--edition", "dev")
    assert result.returncode != 0
    assert "--build" in result.stderr
