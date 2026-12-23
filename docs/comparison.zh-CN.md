# 同类项目与产品定位

调研日期为 2026-12-23。通过 GitHub 搜索桌面供应商切换、原生模型菜单、逐会话路由等关键词，选出七个公开项目。链接固定到当次读取的提交。以下对外部项目的判断来自文档与部分源码，未运行第三方安装包。没有提到某项功能，不代表该项目不支持。

## 结论

最接近的是 **Gaebabi/codex-switch**。它已经实现 Windows 原生菜单、官方直连、按会话路由、空闲时卸载后用原 ID 恢复，以及运行中的请求保持原目的地。仅凭这些能力，无法主张首创。它在多模型注册、独立上下文窗口和跨供应商压缩处理上更成熟。需要这些功能时，优先评估该项目。

本项目专注的场景是同一个模型 ID 同时出现在官方和自选的 Responses 网关。用户能明确选择下一轮由谁处理，保留本轮工具链和当前会话，遇到错误时决定是否转交历史。范围收窄至一条官方线路和一条中转，便于逐次核对凭据、请求去向与重试行为。

## 对比

| 项目及证据 | 已公开的方案 | 本项目的取舍 |
|---|---|---|
| [Gaebabi/codex-switch](https://github.com/Gaebabi/codex-switch/blob/31d624897de871f2897eb8f3f731c51b96e43d32/docs/DESKTOP_MODEL_BACKEND.md#L5-L23) · [恢复流程](https://github.com/Gaebabi/codex-switch/blob/31d624897de871f2897eb8f3f731c51b96e43d32/docs/DESKTOP_MODEL_BACKEND.md#L49-L63) | Windows 后端通过 `CODEX_CLI_PATH` 和独立目录注册模型。在原生 openai 身份上按会话设置 URL。文档描述了同 ID 交接和历史压缩预检。 | 使用单次启动的子进程环境与独立 Codex 目录。可用同一上游 slug 对照两条线路。代价是普通启动无法接管这些聊天。 |
| [TQCAI/codex-model-picker](https://github.com/TQCAI/codex-model-picker/blob/9f69cf229069fc9f8982d6488d4f5518a40700ad/README.md#L3-L13) · [资源处理](https://github.com/TQCAI/codex-model-picker/blob/9f69cf229069fc9f8982d6488d4f5518a40700ad/picker.py#L129-L182) | 针对特定 macOS 版本修改编译资源，空闲持久聊天可保留 ID，运行中拒绝跨供应商，要求外部模型 ID 唯一。 | 无需修改桌面资源。用路由别名区分同名模型，运行中允许预选下一轮。 |
| [AITabby/CodexSplit](https://github.com/AITabby/codexsplit/blob/faab07edca81fccaf634d80a5049947e7b319236/README.md#L71-L85) · [恢复逻辑](https://github.com/AITabby/codexsplit/blob/faab07edca81fccaf634d80a5049947e7b319236/src_v2/codex-provider-bridge.ts#L3944-L3967) | 网关、数据库触发器、账号池和子代理路由，区分重新打开与显式切换。 | 复用原生会话接口，路由另存 SQLite，不向 Codex 数据库安装触发器。没有账号池或按配额自动切换。 |
| [duolahypercho/codex-router](https://github.com/duolahypercho/codex-router/blob/eb47686d2a7304232b3a74913eeec271ee19beb7/docs/CODEX.md#L166-L182) | 为多种客户端管理网关，通过根级 `openai_base_url` 和合并模型目录接入 Codex。 | 官方模型请求交由原生 CLI 直连。没有通用模型协议转换。 |
| [Grails125/codex-model-router](https://github.com/Grails125/codex-model-router/blob/c40eec9412b33db47ab9c430e62b98681e6eeb05/README.md#L85-L103) | 原生菜单、Responses 路由、推理内容处理和压缩适配，Windows 计划任务维持后台服务。 | 转发原始 Responses 正文，临时端口随进程退出释放。要求网关本身兼容工具、流式事件及上下文语义。 |
| [hereww/codextools](https://github.com/hereww/codextools/blob/7a77b6c7a2ec397118f2e6102bd68e13dbe69722/README.md#L37-L62) | 管理桌面配置、历史迁移、插件和启动修复。 | 不接管现有安装、日常配置或批量迁移旧历史。 |
| [farion1231/cc-switch](https://github.com/farion1231/cc-switch/blob/cb338c4b2c1886a74c9e9df37458a7d34bbd2a3b/README.md#L1-L12) · [供应商管理](https://github.com/farion1231/cc-switch/blob/cb338c4b2c1886a74c9e9df37458a7d34bbd2a3b/src-tauri/src/services/provider/mod.rs#L1-L12) | 面向多个客户端的供应商、MCP 与提示词管理。 | 不替代通用配置管理器，只解决同一桌面进程内不同会话的路由。 |

## 如何核验差异

1. 给两个本地模拟服务设置相同的模型 ID 和不同的假凭据。断言每个服务只收到自己的凭据，并核对同 ID 聊天的历史。
2. 模拟工具回合，在首个请求未结束时多次改模型及推理等级。核对后续工具结果的请求仍发往原线路，下一轮按最终选择发送。
3. 注入断流、拒绝和延迟。发送结果不确定时不重发正文，不切到另一家。跨线预选遇到失败时要求重新选择。
4. 多个聊天并发执行，逐条验证 ID、标记和实际请求目的地。客户端控制请求仍由串行工作线程处理，不能由此断言路由切换完全没有排队。

这些是公开版的验收标准。没有对其他项目开展相同基准测试，不能据此声称性能、稳定性或功能覆盖领先。没有引入上述项目的源码或二进制文件。
