"""跨基准评测节点的 Dora / PAOS 对接层（可选依赖，核心模块不导入 dora/forge）。

- ``config``：共享 YAML 的 ``dora:`` 段（endpoint、端口映射、并发与续租）
- ``messages``：Forge ToolEndpoint Wire Protocol 编解码与载荷严格校验
- ``runtime``：provider 状态机（query 工作线程、session 生命周期与控制请求）
- ``main``：Dora 事件循环、``--check-config`` 离线自检与 CLI 入口
"""
