# FBM 半自动化生产系统 (FBM Semi-Automated Production)

面向亚马逊 FBM 上架流程的半自动化生产流水线，涵盖从选品监控、规则匹配、AI 双线内容生产、合规质检到亚马逊 Flat File 模板导出的完整链路。

## 系统架构流程

```text
[Step 1: 选品监控]  <-- 当前开发阶段
   └─ 监控选品系统 / 抓取待上架新品（过滤已处理 SKU）
          │
[Step 2: 数据与规则匹配（本地数据库）]
   └─ 匹配类目节点、FBM 运费模板、违禁词库、基础参考图
          │
[Step 3: Agent Plan API 核心生产（双线并发）]
   ├─► 3A. 文案线：调用文案 Skill ──► 生成标题 + 5点描述 + 详情 + Search Terms
   └─► 3B. 视觉线（核心难点）：
         ├─ 调用视觉规划 Skill ──► 根据产品卖点拆解 6 套独立生图指令（1主图 + 5副图场景）
         ├─ 逐张匹配生图工具 ──► 按顺序/并发生成 6 张图（主图白底合规 + 5张场景/尺寸/卖点图）
         └─ 自动上传图床/OSS ──► 获取 6 个公开直链 URL（供亚马逊表格调用）
          │
[Step 4: 自动化合规质检]
   └─ 文案违禁词/字节长度截断 + 图片分辨率（≥1000px）/链接有效性校验
          │
[Step 5: 写入亚马逊后台上传模板]
   └─ 按官方 Flat File 表头定位，填入文案 + main_image_url + other_image_url1~5 ──► 导出 .xlsx 手动上传
```

## 目录结构

```text
├── scripts/
│   ├── init_env.ps1              # 环境初始化脚本（uv 虚拟环境、目录、Git 与远程仓库绑定）
│   ├── git_sync.ps1              # Git 自动暂存 + Commit + Push 脚本
│   └── git_sync.bat              # Windows 命令行/双击快捷提交推送入口
├── src/fbm_automation/
│   ├── config.py                 # 全局路径与环境变量配置
│   ├── step1_selection/          # [开发中] Step 1: 选品监控与 SKU 去重过滤
│   ├── step2_matching/           # [预留占位] Step 2: 本地数据库与规则匹配
│   ├── step3_production/         # [预留占位] Step 3: Agent Plan API 双线并发生产
│   ├── step4_qa/                 # [预留占位] Step 4: 自动化合规质检
│   └── step5_export/             # [预留占位] Step 5: 亚马逊上传模板导出
└── data/                         # 本地运行数据（受 .gitignore 保护，不上传业务敏感数据）
    ├── db/                       # 本地 SQLite 数据库（已处理 SKU 状态、规则库）
    ├── raw/                      # 原始选品抓取数据
    ├── images/                   # 本地生图缓存
    └── exports/                  # 导出的亚马逊 Flat File (.xlsx)
```

## 快速开始

### 1. 初始化环境与绑定远程仓库

```powershell
# 初始化本地虚拟环境、数据目录与 Git 仓库
powershell -ExecutionPolicy Bypass -File .\scripts\init_env.ps1

# 如需同时绑定远程 Git 仓库地址（GitHub / Gitee 等）：
powershell -ExecutionPolicy Bypass -File .\scripts\init_env.ps1 -RemoteUrl "https://github.com/你的用户名/仓库名.git"

# 如需将本机检测到的 git 与 uv 写入当前用户环境变量 PATH：
powershell -ExecutionPolicy Bypass -File .\scripts\init_env.ps1 -AddToUserPath
```

### 2. 日常提交代码并上传 Git (Commit & Push)

```powershell
# 方式一：PowerShell 指定提交说明并自动推送到远程
powershell -ExecutionPolicy Bypass -File .\scripts\git_sync.ps1 -Message "feat(step1): 完成选品监控基础抓取"

# 方式二：CMD 或直接运行批处理脚本
.\scripts\git_sync.bat "feat(step1): 更新选品过滤逻辑"
```
