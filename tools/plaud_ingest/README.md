# Plaud 原音频归档

`python3 -m tools.plaud_ingest sync` 通过固定版本官方 CLI 列举个人空间录音，分页读取 AUDIO 对象并下载到 `contexts/memory/plaud/archive/`。按录音、音频对象及内容版本归档；回执包含原始时间戳、MIME、大小、SHA-256 和完整解码结果。重复运行校验已有文件并跳过下载，远端删除不删除本地历史。`python3 -m tools.plaud_ingest status` 查看最近结果，失败详情保存在私有 `last-run.json`。此入口只保存原音频，不发起转写、摘要或记忆提炼。原音频仍需独立备份；现有外置盘备份涵盖归档目录，断盘时等待接回。

运行依赖：Python 3.11+、系统 libsndfile，以及私有 `contexts/memory/plaud/vendor/` 中 Node.js 24.23.0 和 `@plaud-ai/cli` 0.3.16。官方 CLI 经浏览器 OAuth 登录，凭据保留在用户主目录 `.plaud`，不复制到仓库或备份；调用时禁用 CLI 遥测。新版使用 `recordings list/get`，与旧帮助页的 `files/audio` 不同。CLI 单文件下载上限 512 MiB，解码不支持、权限失效、大小不符或下载时版本变化均记失败并保留已有归档，后续运行重试。每轮扫描有界分页；列表不是云端原子快照，持续新增文件由后续运行补齐。本机定时接线使用现有 Process Launcher 的私有 YAML，每 15 分钟检查一次、禁止重叠；电脑休眠或关机期间不会下载。测试：`python3 -m unittest discover -s tools/plaud_ingest/tests -v`。
