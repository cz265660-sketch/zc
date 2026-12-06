"""Step 1 选品监控系统入口（转发至 AMZ Watch Web 服务）。"""

from __future__ import annotations

from fbm_automation.step1_selection.server import run_server

if __name__ == "__main__":
    run_server()
