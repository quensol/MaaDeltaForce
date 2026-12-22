from __future__ import annotations

import sys
from pathlib import Path

# 确保从任意工作目录启动时都能找到 agent 包
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from maa.agent.agent_server import AgentServer
from maa.tasker import Tasker

from agent.actions import BlackSiteCraftOrchestrator, BlackSiteFetchProfitsAction


def main() -> int:
    Tasker.set_log_dir(str(PROJECT_ROOT / "debug"))

    if len(sys.argv) < 2:
        print("Usage: python agent/main.py <socket_id>")
        print("说明：该脚本由 MaaFramework 通用 UI（如 MXU / MFA / MaaPiCli）通过 interface.json 自动拉起。")
        print("      如需直接命令行运行，请使用: python maa_runner.py")
        return 1

    socket_id = sys.argv[-1]
    AgentServer.register_custom_action("BlackSiteFetchProfitsAction", BlackSiteFetchProfitsAction())
    AgentServer.register_custom_action("BlackSiteCraftOrchestrator", BlackSiteCraftOrchestrator())

    print(f"[MaaDeltaForce Agent] 启动 AgentServer, socket_id={socket_id}")
    AgentServer.start_up(socket_id)
    AgentServer.join()
    AgentServer.shut_down()
    return 0


if __name__ == "__main__":
    sys.exit(main())
