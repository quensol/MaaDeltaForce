# MaaDeltaForce · Linux 版

在 **无头 Linux**（无桌面、无 Windows）上运行本项目的自动收菜/制造流程。
用 **headless Chrome + Chrome DevTools Protocol** 替代 Windows 侧的
`maaend-cloud.exe`（WebView2 外壳）与 `PrintWindow` 截图 / `PostMessage` 点击。

## 为什么可行

| 需求 | Windows 实现 | Linux 实现 |
|---|---|---|
| 云游戏载体 | `cloud-shell/maaend-cloud.exe`（WebView2） | 腾讯 START **网页版**云游戏（`start.qq.com`，URL 带 `webcg_common=1`） |
| 抓帧 | `PrintWindow`（Win32 后台抓帧） | CDP `Page.captureScreenshot` |
| 输入 | `PostMessage`（Win32 消息） | CDP `Input.dispatchMouseEvent` / `dispatchKeyEvent` |
| 控制器 | `maa.controller.Win32Controller` | `cdp_controller.CdpCloudController`（`CustomController`，项目原有） |
| 识别 | MaaFramework + PP-OCRv6 | **完全相同**（`resource/pipeline/*.json` 与 onnx 模型跨平台） |

`maafw` 的 Linux wheel 自带 `libMaaFramework.so` / `libMaaCustomControlUnit.so`，
无需额外下载核心库。

## 安装

```bash
# 1) 系统依赖：一个带 H.264 私有编解码的浏览器（关键！开源 Chromium 不带 H.264，云游戏会黑屏）
#    推荐 Google Chrome：
wget https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
dpkg-deb -x google-chrome-stable_current_amd64.deb ~/chrome-root   # 免 root
export MAA_CHROME=~/chrome-root/opt/google/chrome/chrome

# 2) 中文字体（否则 OCR / 截图里中文是豆腐块）
sudo apt install fonts-noto-cjk        # 或者免 root：apt-get download + 解到 ~/.fonts

# 3) 【强烈建议】把当前用户加进 render/video 组，启用 iGPU 硬解
sudo usermod -aG render,video "$USER"
# 重新登录（或重启）后生效，验证：
#   test -r /dev/dri/renderD128 && echo OK
# 实测收益（i3-7100 + HD 630，1080p 云游戏）：
#   软解 SwiftShader：Chrome 353% CPU，整页 OCR 12s
#   硬解 VA-API    ：Chrome 102% CPU，整页 OCR 1.4s

# 4) Python 依赖（不要装 pywin32 / PySide6）
python3 -m venv .venv-linux
.venv-linux/bin/pip install -r requirements-linux.txt
```

## 使用

```bash
# 首次：拉起外壳并扫码登录（登录态保存在 cloud-shell/cache/linux-chrome，勾选「下次自动登录」即可长期免扫码）
.venv-linux/bin/python linux/launch_cloud_linux.py --state
.venv-linux/bin/python linux/launch_cloud_linux.py --screenshot /tmp/qr.png   # 需要扫码时取二维码

# 进特勤处
./linux/run_maa.sh --task EnterBlackSiteEntry

# 单次收菜 + 制造（只识别不操作加 --dry-run）
./linux/run_maa.sh --task BlackSiteAutoCraftEntry --dry-run
./linux/run_maa.sh --task BlackSiteAutoCraftEntry

# 无人值守循环（含断流省云游戏时长）
./linux/run_maa.sh --task BlackSiteProfitLoopEntry --profit --level all --loop
```

启动器子命令：`--state` 打印页面状态、`--screenshot PATH` 存图、
`--stop` 断流（立即停止消耗云游戏时长）、`--kill` 关掉 headless Chrome、
`--no-vaapi` 强制走软解。

推理后端（有 Intel 核显时可尝试走 WebGPU）：
```bash
./linux/run_maa.sh --task EnterBlackSiteEntry --inference webgpu
```

## 长期挂机

### ⚠️ 改完脚本必须重启循环

`bash` 在进入 `while` 循环时就把整个循环体解析完了，**之后修改 `maadf_loop.sh` 不会生效**。
（真实踩坑：加了「冻结自愈」却没有重启循环，结果 54 轮全部空转、白挂 43 小时，
期间画面一直黑屏。）

```bash
./linux/restart_loop.sh        # 停旧循环 -> 清残留 runner -> 结束会话 -> 启动新循环
```

### 停机窗口（`config/hold_until`）写一个 epoch 秒进 `config/hold_until`，循环会一直休眠到该时刻才开始登录云游戏：

```bash
echo $(( $(date +%s) + 8*3600 )) > config/hold_until   # 8 小时后才上线
rm -f config/hold_until                                 # 取消窗口，立即生效
```

对 cron 的 `@reboot` 与每小时守护同样有效（重启后也不会提前登录），过期后自动清理。

### 云游戏时长台账

每轮结束时自动读侧边栏「剩余时长」记账，方便看用量：

```bash
./linux/cloud_time.py --show          # 最近记录（含每次差值）
# config/cloud_time.csv  时间 / 剩余分钟 / 较上次消耗
# 低于阈值（默认 60 分钟，MAA_CLOUD_TIME_WARN_MIN 可调）会写 cloud_time_alert.json 并告警
```

### 收菜节奏（默认约 8 小时一次）

默认**不会**"一有工作台完工就上线"，而是等到 **工作台（子弹）** 和
**防具台（护甲）** 都完工后，才统一上线领取 + 补造一次 —— 节奏大约 8 小时。
这样做一是避免"每 2 小时上线一次"的高频操作痕迹，二是减少云游戏会话次数。

非门控部门（技术中心/制药台）先完工也不触发上线，会在下一次统一收菜时一起领取。

可在 `user_config.yaml` 调整门控部门：

```yaml
# 等到这些制造台都完工后再统一领取（子弹=work，护甲=armor）
collect_gate_departments:
  - work
  - armor
```

- `collect_gate_departments: [all]` → 退化为"任何一个台完工就收"（旧行为）
- 环境变量 `MAA_COLLECT_GATES="work,armor,tech"` 可临时覆盖
- 门控台处于「空闲/待领取」时会**立即**动作（否则会一直空转）
- 门控台被满仓阻塞时，改为每 `stash_full_retry_interval`（默认 30 分钟）复检

```bash

# 方式 A：crontab（免 sudo，推荐；装了 @reboot + 每小时守护，flock 保证单实例）
./linux/install_cron.sh
crontab -l | tail -6          # 查看
./linux/install_cron.sh --remove

# 方式 B：systemd 用户服务（需要 loginctl enable-linger 才能开机常驻）
mkdir -p ~/.config/systemd/user
cp linux/systemd/maa-deltaforce.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now maa-deltaforce.service
journalctl --user -u maa-deltaforce -f
```

日志：`debug/linux/loop_YYYYMMDD.log`（保留 7 天，`maadf_loop.sh` 自动切分）。

## 二级密码（G.T.I. 安全验证）

购买材料、开造、进仓库会触发二级密码弹窗。本项目原先（含 Windows 版）**没有**任何处理逻辑，
Linux 版已补齐：

1. 把密码写进 `config/local_secrets.yaml`（已在 `.gitignore`，权限建议 600）：
   ```yaml
   second_password: "你的二级密码"
   ```
   或用环境变量 `MAA_SECOND_PASSWORD`。
2. `agent/actions.py::_maybe_handle_security_verify()` 会在 **领取 / 购买 / 开造** 之后
   检测弹窗 → 点输入框 → `InputText` 送入密码 → 点「确定」。
3. 密码未配置时只告警不猜测（避免把账号试锁）；密码错误会打印告警并放弃本次操作。

## 关键实现细节（踩过的坑）

1. **视口必须正好 1280×720**
   `--window-size=1280,863` 在 `--headless=new` 下得到 `innerWidth/innerHeight = 1280x720`，
   与 `resource/pipeline/*.json` 里所有 ROI 的标定一致。启动器会在视口不符时告警。

2. **`--force-device-scale-factor=1` + `--window-size` 缺一不可**
   UA 用 `--user-agent` 在启动时固定（避免每次导航后要用 CDP 重新覆盖，容易被页面重置）。

3. **`cdp_controller._to_css` 的截图尺寸不能猜**
   原实现把 `_raw_w/_raw_h` 硬编码成 `1920x1080`，若首次点击发生在首次截图之前，
   所有坐标会被按 1920→1280 缩小 1/1.5，表现为「鼠标能 hover、点不中按钮」。
   现已改为：未抓过图时按 1:1，抓图后按真实比例。

4. **断流即停止计费**
   `--stop` 只是把页面导航到 `about:blank`（不关浏览器），登录态与浏览器进程都保留，
   下次 `ensure_cloud()` 会自动导航回去。

5. **CPU 开销与硬解**
   - 软解（无 render 权限，SwiftShader）：Chrome 约 **353%**，整页 OCR **12s**
   - 硬解（VA-API，需 render/video 组）：Chrome 约 **102%**，整页 OCR **1.4s**
   启动器会自动探测 `/dev/dri/renderD*` 可读写后启用
   `--use-angle=gl-egl --enable-features=VaapiVideoDecoder,...`，无需手工加参数。
   若出现黑屏/花屏，用 `--no-vaapi` 回退软解。

6. **ESC 侧边菜单死锁**
   `_ensure_back_on_craft_page` 的兜底会按 ESC；而在 3D 备战室里 ESC 打开的是左侧房间菜单
   （离开特勤处 / 退出游戏），原 `PopupDismissEscMenu` 的 ROI 认不出来 → 无限循环。
   新增 `EscRoomSideMenu` 节点（ROI `[110,280,190,145]`）用 ESC 关掉它，已加入
   `EnterBlackSiteEntry` 与 `CloudStartEntry` 的 next 列表。

## Linux 实测踩坑速查

| 现象 | 根因 | 处理 |
|---|---|---|
| 能 hover 但点不中按钮 | 播放器进入 pointer lock 后，绝对坐标的 `mousedown` 被内部丢弃；或 `_to_css` 用了猜测的截图尺寸（硬编码 1920x1080） | 注入脚本拦截 `requestPointerLock`；`_raw_*` 改为由 `screencap()` 实测写入，未抓到图时按 1:1 |
| 识别全灭、ROI 全部偏 56px | 退游后 START 把页面放进 popup 窗口，`innerHeight` 变成 776 | `ensure_cloud` + `screencap` 双重自愈，强制 `Emulation.setDeviceMetricsOverride(1280x720)` |
| CDP 连到了错误的页面 | 退游时播放器 `window.open` 出 `/webgame/pre-playing/` 标签 | 注入脚本把 `window.open`/`target=_blank` 改成同标签跳转；`close_extra_pages()` 只留一个标签；`_discover_ws_url` 优先 `/game/` 页 |
| 退游后停在 pre-playing 页点不动「启动游戏」 | 该按钮被「完成游戏」模态弹窗遮挡 | `ensure_cloud` 检测到 `pre-playing` 直接导航回游戏页（该页的「启动」已验证可用） |
| 3D 备战室按 ESC 变成死循环 | ESC 打开的是左侧房间菜单（离开特勤处/退出游戏），原 ROI 认不出 | 新增 `EscRoomSideMenu` 节点，用 ESC 关掉它 |
| 联机行情整条链路失败 | moligod 快照是 AES-256-GCM；Windows 回退用 `bcrypt.dll`，Linux 没有 | `requirements-linux.txt` 增加 `cryptography` |
| `--sync-user-config` 报 `'list' object has no attribute 'fa'` | `CommentedSeq` 的元素是普通 list，没有 `.fa` | 显式构造内层 `CommentedSeq` 再设 flow style |
| 循环跑几轮后卡死不再前进 | 云游戏空闲会退回大厅，而 CustomAction 内部**嵌套** `context.run_task("EnterBlackSiteEntry")` 在 Linux 上不能可靠恢复 | `_run_one_cycle` 重试 3 次；仍失败则连续 3 轮后结束进程，由 `maadf_loop.sh` 重启（新进程走**顶层**任务，实测 41s 就能进特勤处） |

## 已知限制

- 视觉链路依赖 START 网页版的 UI；平台改版可能使 ROI 失效（届时需重标 ROI）。
- 无 GUI：不包含 `gui/`、自更新（`agent/updater.py` 是 Windows 包更新）、反馈上传。
- 云端侧存在空闲超时：长时间不操作，游戏会退回模式选择界面。顶层
  `EnterBlackSiteEntry` 可自动恢复（实测 24–42s）；但 **CustomAction 内部的嵌套
  `run_task` 恢复在 Linux 上不可靠**，所以循环依赖 `maadf_loop.sh` 的进程重启兜底——
  这也是推荐用 `maadf_loop.sh` / cron 而不是裸跑 `maa_runner.py --loop` 的原因。
- 未验证：账号二级密码弹窗的真实命中（本轮采购未触发该弹窗，节点链已就位但尚无实测证据）。
