# LabOps 鸿蒙客户端

Labops 是 ArkUI 原生应用。用 DevEco Studio 打开 `harmony/`。首次打开时填写电脑网关的 HTTPS 地址和一次性配对码，也可以点「预览离线概览」，用示例任务体验搜索和筛选。通过 AppGallery Connect 分发前需要签名，手机通过已获准的测试版本安装。

当前 [2.0.4 Release 构建包](assets/appgallery/2.0.4/Labops-2.0.4-unsigned.app) 使用 `com.labops.companion`、VersionCode `2000004`。上传测试前需要用该应用的发布身份签名。内置助理、桌面转交和训练监测的说明见 [2.0 计划与验收记录](PLAN-2.0.md)。

## 配对手机助理

在已经初始化 LabOps 的 Windows 电脑上，从仓库根目录执行以下命令，并保持这个窗口运行：

```powershell
.\labops.cmd mobile serve --pair --assistant
```

在终端查找 `pair.code` 和 `pair.expiresAt`。服务监听 `127.0.0.1:18741`。已有服务在运行时，可另开窗口执行 `.\labops.cmd mobile pair --assistant`。省略 `--assistant` 时，配对码仅授予概览权限。已配对的手机可以在电脑上用 `.\labops.cmd mobile private-runs` 按配对时间找到设备标识，再执行 `.\labops.cmd mobile enable-assistant <device>`。手机刷新后即具备助理权限，继续使用原凭据和该设备已有的运行摘要授权。

要在特定手机上查看机密项目的运行摘要，在电脑执行 `.\labops.cmd mobile private-runs`，按配对时间找到该手机的 `device`。执行 `.\labops.cmd mobile private-runs --allow <device>` 后，在手机上刷新即可。授权只绑定这次配对，允许读取运行的项目、名称、状态和时间。撤回使用 `--deny <device>`。重新配对后需要重新授权。1.0.1 在列表中显示摘要；带详情的客户端可以点开条目。

以下入口对应当前源码版本。

1. 在「设置」的「DeepSeek 助理」录入 API Key。电脑验证后使用 Windows 当前用户的 DPAPI 保存。回到「助理」即可发消息、读流式回复或打开历史会话。
2. 在「设置 → 桌面协作 → 管理会话」添加原会话 ID 和好记的名字，如“训练实施”。为这个会话选择“允许直接联系”或“每次确认”。之后在聊天里说“让训练实施看看实验为什么变慢”，DeepSeek 会查询已授权的目标。需要确认时，打开「收件箱」查看原文并决定。绑定桌面原线程和经 MCP 领取的步骤见下文。
3. 在「实验」中选择运行查看阶段、吞吐、曲线及预计结束时间。只记录单阶段进度的任务可以估算该阶段结束，要得到整项实验 ETA，还需要完整阶段计划或显式的全实验进度。点击订阅可设置提前提醒。「设备」展示电脑及 GPU 的最近一次采样。
4. 在「收件箱」查看待审批、代理回复和训练提醒。应用内列表可独立使用。锁屏送达还需要手机通知授权、华为 Push Kit 服务配置和正确签名的应用。

## 在手机上查桌面会话

已获准查看私密运行的手机，可以再按项目向该设备的 DeepSeek 助理开放训练摘要。在电脑运行 `labops.cmd mobile assistant-runs --device <device> --allow <repo-id>`。用 `--deny` 可撤回该项目，省略这两个选项可查看共享列表。只有一台活跃助理设备时可省略 `--device`。这项授权只供查询，撤销手机的私密运行权限会一并清除它。

电脑可按配对设备共享已注册的非机密项目的对话记录。在下列命令中替换设备标识和仓库 ID。只运行第一行可查看已共享项目。只有一台活跃助理设备时可省略 `--device`。

```powershell
.\labops.cmd mobile thread-share --device <device>
.\labops.cmd mobile thread-share --device <device> --allow <repo-id>
.\labops.cmd mobile thread-share --device <device> --deny <repo-id>
```

对于从通用目录打开的 Claude Desktop 会话，可以把一条明确指定的原对话共享给该设备。电脑会核对桌面会话标识和本地记录，再按会话读取。使用相同参数将 `--allow` 改为 `--deny` 即可撤回该单条授权。

```powershell
.\labops.cmd mobile thread-share --device <device> --allow <repo-id> --claude-session <local_session_id>
```

在助理里可以问“昨天 Claude 和 Codex 在这个项目里怎么解释训练变慢？”DeepSeek 可用 `list_threads` 查会话目录，用 `query_threads` 按词搜索或阅读某个会话。查询结果带有来源和会话名称，有记录时间时可以定位到具体消息。会话更新时间仅表示整个会话的最近更新。结果覆盖部分记录时，助理应说明查询范围。未匹配、未授权和来源不可用会分别返回。若还需转交，请在看到查询结果后另发一条消息，写明投递目标和正文。

在运行网关的电脑上，可用 PowerShell 7 检查当前服务是否加载查询工具。输入已配对助理设备的令牌，以下请求仅访问本机状态接口。默认端口为 18741，运行在其他端口时替换它。

```powershell
$deviceToken = Read-Host '助理设备令牌' -AsSecureString
$state = Invoke-RestMethod http://127.0.0.1:18741/mobile/v2/chat/status -Authentication Bearer -Token $deviceToken -AllowUnencryptedAuthentication -MaximumRedirection 0
$state.historyTools
```

已加载时输出 `list_threads` 和 `query_threads`。具体可读项目由 `mobile thread-share` 显示，单个桌面绑定也可由宿主单独授权读取。

## 真实手机：Tailscale Serve 私网 HTTPS

手机和电脑需要在同一个 tailnet，且 tailnet 已启用 HTTPS 证书。已有的 443 公网 Funnel 路由保持不动；本次私网连接单独使用尚未被 Funnel 或 Serve 占用的 8443。先用下面的只读命令检查，确认 8443 空闲后再配置 Serve。

Windows 上可以显式使用 Tailscale CLI 的绝对路径：

```powershell
$tailscaleExe = 'C:\Program Files\Tailscale\tailscale.exe'
& $tailscaleExe serve status
& $tailscaleExe funnel status
```

在管理员 PowerShell 中配置私网 Serve（目标和 API 路径都保留 `/mobile`）：

```powershell
& $tailscaleExe serve --bg --https=8443 --set-path=/mobile http://127.0.0.1:18741/mobile
.\labops.cmd mobile serve --pair --assistant
```

`$tailscaleExe` 若安装在其他位置，先改成实际的 `tailscale.exe` 路径。Serve 状态会显示 tailnet 内可访问的 HTTPS 主机名；手机里只填写 `https://<主机名>:8443`，不要再附加 `/mobile`，再输入启动终端显示的一次性 `pair.code`。配对码默认十分钟内有效，只能使用一次；手机令牌默认三十天有效。需要停止该私网路径时，先停止 `mobile serve`，再执行：

```powershell
& $tailscaleExe serve --https=8443 --set-path=/mobile off
```

命令格式参见 [Tailscale Serve 官方文档](https://tailscale.com/docs/reference/tailscale-cli/serve)。

如果明确需要公网访问，才使用已有的 443 Funnel 配置；先检查 `/mobile` 路径，再沿用现有路由，不要为了私网手机连接重设 443：

```powershell
& $tailscaleExe funnel status
& $tailscaleExe funnel --bg --https=443 --set-path=/mobile http://127.0.0.1:18741/mobile
```

手机丢失或需要重置时，在电脑执行 `.\labops.cmd mobile revoke --all`，它会同时作废已配对令牌和尚未使用的配对码。

## 接入原对话和训练队列

在绑定的 Windows 主机上，实验主机工具和原线程绑定工具均可从仓库根目录调用。PowerShell 示例使用项目解释器。

```powershell
$env:PYTHONPATH = 'src'
.\.venv\Scripts\python.exe -m labops.mobile_host device list
.\.venv\Scripts\python.exe -m labops.mobile_native --help
.\.venv\Scripts\python.exe -m labops.mobile_host template add --help
.\.venv\Scripts\python.exe -m labops.mobile_host grant add --help
```

桌面绑定把配对手机、目标别名所对应的 target ID、仓库和原线程对应起来。Codex 目标忙时，LabOps 等待后续空闲窗口。指定 `request_id` 的发送如果未收到明确回执，先查询原账本和会话记录。桌面原生通道需要该会话的桌面所有者可用。没有可用原生通道的代理，可在支持 MCP 的客户端配置 `python -m labops.mobile_peer`，使用私网 HTTPS 地址 `LABOPS_PEER_ORIGIN`、原线程 `LABOPS_PEER_THREAD` 和手机授权产生的 `LABOPS_PEER_TOKEN`。只有领取、回复才会改变相应交接的状态。Gemini 链接由用户在手机添加，打开链接与代理回传分别显示。

训练需要已登记且受信任的仓库、受管入口模板，以及设备对该仓库的限时授权。默认交给 Codex。选择由 DeepSeek 接管时，手机授权、主机回退配置和 background 主机的既有授权均须满足。已由另一方领取的启动请求继续按同一队列项核对。首次使用时可先打开「实验」查看队列和权限，再决定要开放哪一个仓库和入口。

### 用 Codex 桌面内置工具接收手机消息

在手机为目标开启「允许直接联系」或选择每次确认，再由电脑操作者为这部手机绑定原线程。以下命令在仓库根目录运行，参数取自该手机和已登记的仓库。

```powershell
$env:PYTHONPATH = 'src'
.\.venv\Scripts\python.exe -m labops.mobile_native bind --device-id <设备ID> --target-id <目标ID> --repo-id <仓库ID> --thread-id <原线程UUID> --connector codex_app
```

具有用户投递授权的 Codex 桌面会话使用 `codex_delivery_claim` 领取手机的请求 ID 和目标线程，按返回值调用一次 `send_message_to_thread`，再用 `codex_delivery_finish` 登记受理结果。加载新代码的手机网关会主动准备待领取的消息，并核对终态回复。网关仍在运行旧版本时，桌面端也可以按原请求 ID 领取，用 `desktop_status` 核对终态并把回复写回手机。DeepSeek 可通过 `handoff_inbox` 读取结果。此绑定只用于这部手机与该线程的消息往来，训练和查看线程历史各有独立的授权。电脑可以用 `mobile_native unbind --device-id <设备ID> --target-id <目标ID>` 撤回绑定。

## 让手机显示训练预计结束时间

在 LabOps 登记为可公开监测的仓库中，把采样写入已登记运行的 `<repo>/runs/<本次运行>/`。启动时可写一份 `progress.json`，说明本次计划。例如，下面的 `12000` 是整个实验的总步数。

```json
{"timestamp":"2026-12-01T10:00:00Z","phase":"train","totalSteps":12000,"progressScope":"experiment"}
```

训练期间向同目录的 `metrics.jsonl` 追加 UTF-8 JSON，每个采样独占一行。使用采样发生时的 UTC 时间，写完换行并刷新文件。手机按进度变化估算剩余时间，图上的 loss 和吞吐保留各自单位。

```jsonl
{"timestamp":"2026-12-01T10:01:00Z","step":120,"loss":1.83,"samples_per_second":64}
{"timestamp":"2026-12-01T10:02:00Z","step":240,"loss":1.61,"samples_per_second":63.5}
{"timestamp":"2026-12-01T10:03:00Z","step":360,"loss":1.53,"samples_per_second":64}
```

若训练后还有验证或导出，把这个计数标为 `"progressScope":"stage"`。阶段切换时同步更新 `progress.json` 的阶段名、计数和目标。只写 JSONL 的运行可以随采样重复上报这些字段，便于电脑重启后从最近的日志重建当前计划。单个文件正在重写时，另一份有效数据仍可显示。进度过期会暂停结束时间预测。排队预计开始时间还取决于占卡任务何时结束，以及前方队列项是否有可参考的用时。

## 数据和通知

公网扫描者可以发现域名。手机经 HTTPS 访问网关，读取数据还需要已配对设备的令牌。v1 概览和监测查询只读业务库。手机凭据摘要存入独立的 `mobile-credentials.db`，助理的聊天、目标、授权、收件箱和投递记录保存在对应的本机助理目录。原生桌面发送与已授权的训练操作会写对应的业务记录。概览默认隐藏机密项目和来源不明的记录。电脑可单独对某次手机配对授权查看机密项目的运行摘要。

手机把主机和令牌保存在本机 Asset 安全存储中。概览保存在应用内存中。电脑上的原始 LabOps 数据库沿用现有的磁盘保护方式。

华为系统通知可由主机显式开通，在主机配置 `LABOPS_HUAWEI_PUSH_ENABLED`、`LABOPS_HUAWEI_PUSH_SERVICE_ACCOUNT_FILE` 和 `LABOPS_HUAWEI_PUSH_PROJECT_ID`。手机登记 Push Kit 令牌后，锁屏内容只提示打开 Labops 收件箱，正文在设备认证后查看。云端受理状态与真机送达分别记录。原有通知作业仍支持 `.\labops.cmd notify run --inbox-only`。

## 下次上传测试包前

- 在 AppGallery Connect 核对 `com.labops.companion` 所属项目已开通 Push Kit，再核对本次发布签名使用的 Profile 包含推送权益。
- 在已配对的测试手机安装该签名版本，打开「设置 → 系统通知 / Push Kit → 开启系统通知并登记」。电脑配置好该项目的推送服务账号后，检查手机显示「已配置 · 已登记」，并用一条测试通知核对真机收件。

## 真机调试

在 DevEco Studio 中选择 `entry` 模块，连接已开启开发者模式和 USB 调试的鸿蒙手机。工程默认生成未签名 HAP。真机安装前，使用自己的华为开发者账号在本机配置调试签名，启用签名构建后再运行到设备。签名私钥、密码和调试证书保存在本机。
