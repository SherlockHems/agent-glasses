"""把本机 codex 关成只会想。意识流（stream/model.py）和慢思考（core/slow.py）起 codex 都走这里。

直接起 codex 会带上三样你没打算给它的东西：你自己的全局 AGENTS.md、记忆和插件；账号上挂着的邮箱、日历、网盘连接器；命令行。
所以：
- 另起一个 CODEX_HOME，只连登录文件
- 不读你的 config.toml 和规则，关掉连接器、命令行、子代理、电脑操作
- 认不出这些开关的 codex 版本，直接不用（BoxError），不敢保证关得住
沙箱（--sandbox read-only）和空的工作目录由调用方给，再兜一层。
"""
import os
import subprocess
import tomllib

OFF = """apps plugins remote_plugin plugin_sharing multi_agent multi_agent_v2 computer_use browser_use browser_use_external
browser_use_full_cdp_access in_app_browser image_generation goals hooks view_image tool_suggest code_mode_host unified_exec sleep_tool
workspace_dependencies memories shell_tool shell_snapshot skill_mcp_dependency_install pets external_agent_memory_import auth_elicitation
tool_call_mcp_elicitation in_app_chat in_app_voice model_catalog_in_context model_catalog_lookup command_sessions_world_state
guardian_approval""".split()
PLAIN = ("project_doc_max_bytes=0", "skills.include_instructions=false", "include_permissions_instructions=false",
         "include_environment_context=false", "include_apps_instructions=false", 'approval_policy="never"')


class BoxError(Exception):
    pass


def real_home():
    return os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex")


def own_model():
    """你在 codex 里平时用的模型和思考档。不读你的配置，但这两样照旧。→ 命令行参数"""
    try:
        with open(os.path.join(real_home(), "config.toml"), "rb") as f:
            c = tomllib.load(f)
    except (OSError, ValueError):
        return []
    out = ["-m", c["model"]] if isinstance(c.get("model"), str) else []
    if isinstance(c.get("model_reasoning_effort"), str):
        out += ["-c", f'model_reasoning_effort="{c["model_reasoning_effort"]}"']
    return out


def flags(off, web=False):
    cmd = ["--ignore-user-config", "--ignore-rules", "--no-subagents", "--skip-git-repo-check",
           "-c", f'web_search="{"live" if web else "disabled"}"']
    for x in PLAIN:
        cmd += ["-c", x]
    for f in off:
        if not (web and f == "code_mode_host"):             # 联网搜索走这个通道，只在查资料那一次打开
            cmd += ["--disable", f]
    return cmd


class Box:
    def __init__(self, codex, home):
        self.codex, self.home = codex, home
        os.makedirs(home, exist_ok=True)
        real, link = os.path.join(real_home(), "auth.json"), os.path.join(home, "auth.json")
        if os.path.exists(real) and not os.path.lexists(link):
            os.symlink(real, link)
        try:                                    # 版本不同，开关名单不同；它不认识的开关就是它没有那个功能
            out = subprocess.run([codex, "features", "list"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                 timeout=60, env=self.env()).stdout
        except (OSError, subprocess.TimeoutExpired) as e:
            raise BoxError(f"起不了 codex：{e}") from e
        known = {line.split()[0] for line in out.splitlines() if line.strip()}
        if "shell_tool" not in known:           # 连命令行开关都认不出，就不敢保证关得住
            raise BoxError("这个版本的 codex 列不出功能开关，升级后再用")
        self.off = [f for f in OFF if f in known]

    def env(self):
        return {**os.environ, "CODEX_HOME": self.home}

    def flags(self, web=False):
        return flags(self.off, web)
