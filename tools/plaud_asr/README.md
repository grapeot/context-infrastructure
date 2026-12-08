# Plaud 手动离线转写

这是 [Plaud 离线处理](../../docs/chat_context/overview.md) 的手动流程，不是常规语言路由或后台部署。输入必须是 Plaud 已验收的**本地归档版本**。当前只执行 `whisper-medium`，不新下载模型，不改变 Plaud 同步、搜索索引或长期记忆。

已经部署后台的机器，见下方[后台自动转写](#后台自动转写)。本节的五分钟限制仅适用于手动试点入口。
后台出稿后的本机全文查询见[手动全文搜索](#手动全文搜索)，手动试点产物不入索引。

## 在本机运行

机器私有配置位于 `contexts/memory/plaud/asr/deployment.json`。可参考 [部署示例](deployment.example.json) 接入已有的 `faster-whisper` 环境和 `medium` 权重。环境缺失、版本不同、权重校验不符或 Linux `libseccomp.so.2` 无法启用时，命令会停止，不会切到云端。示例中的相对路径从 Context 仓库根目录解析；安装新依赖或更换权重不属于此命令。

在仓库根目录手动指定 `contexts/memory/plaud/archive/<归档键>/receipt.json` 所在目录的 64 位小写十六进制目录名：

```bash
python3 -m tools.plaud_asr run --source-key '<归档键>'
```

首期只接收当前归档使用的 Ogg 音频，最长 5 分钟，CPU int8、2 线程、一个 ASR 进程。运行前检查可用主机内存（3 GiB 试点门槛，不是模型的实测上限）；任务冲突、长录音或缺资源会停止并给提示。推理子进程先验证系统调用过滤能阻止网络连接，再读取私有音频；不从模型名解析远程权重。

## 查看结果和重试

命令只打印运行状态、报告位置和性能指标，不打印转写正文。结果在私有的 `contexts/memory/plaud/asr/runs/<运行键>/`：

- `review.html`：在 Mini PC 文件管理器中双击打开，点时间戳可以回听原音。
- `transcript.json`：原始模型转写和原音时间位置。语言字段只来自此次 `medium` 推理，**不是多窗口语言识别，也未参与此次选模**。
- `receipt.json`：原音版本及哈希、选模原因、模型／推理版本、运行指标和结果校验值。状态完成只代表转写成功，不代表内容正确或索引完成。

同一原音版本、相同策略与模型身份再次提交时会复用已校验结果，不覆盖旧档。失败不发布结果，推理失败回执留在 `asr/failures/`，可重新提交。原件和结果留在本机；不自动运行、不作为观察者输入。

合成测试、故障重试和 Linux 网络隔离探针：

```bash
python3 -m unittest discover -s tools/plaud_asr/tests -v
```

## 按需验证：Parakeet 德语对照与 Whisper Tiny 多窗口语言识别

验证入口与正式手动入口分开。只能比较已经人工判断是德语的指定录音和**同版本**的 `medium` 已验收运行；额外指定的本地录音只跑 Tiny。此入口不消耗语种标签做实际选模，也不会把候选标成已准入。

准备阶段和推理阶段分开。只在已授权下载时执行：

```bash
base=contexts/memory/plaud/asr/evaluation
umask 077
python3 -m venv "$base/.venv"
"$base/.venv/bin/python" -m pip install 'sherpa-onnx==1.13.7' 'av==19.0.2' 'numpy==2.5.5'
python3 -m tools.plaud_asr.prepare_evaluation
```

下载只读取固定版本的公开模型权重并校验哈希，不打开本机录音。Tiny 重用 `medium` 的现有运行环境；Parakeet 使用独立运行环境。可重建的权重位于 `evaluation/.cache/models/`，匹配现有备份排除规则。

```bash
python3 -m tools.plaud_asr.evaluate \
  --german-source-key '<德语归档键>' --medium-run-id '<同一录音的 medium 运行键>' \
  --lid-source-key '<额外归档键，可省略或重复>'
```

结果在 `asr/evaluation/runs/<运行键>/`：并排回听页、Tiny 各时间窗候选、Parakeet 原始输出和回执。Tiny 按有声时长分散取样，少于 3 秒有声不猜；候选分数门槛仅供试验，不是校准置信度，也不能证明句内语言切换。Parakeet 用共享语音检测切片（最长 18 秒），回听标记只定位切片，不声称句级或词级对齐。Parakeet 和 `medium` 共用原音及 CPU 双线程，但切片和解码不同；时耗区分共享 VAD、模型加载与转写。没有人工参考稿就不报告准确率。

德语评估也可显式加 `--candidate qwen3-asr-0.6b` 或 `--candidate qwen3-asr-1.7b`，同样复用已存在的 `medium` 回执。Qwen 自动识别输入语言，不由 Tiny 选择；`1.7B` 仍须通过内存余量检查。此处的 SenseVoice Small 转换版不支持德语，不能用于这一路径。

### 中文候选的手动对照

使用同一 Sherpa CPU 环境，但要显式选择下载项和推理候选。`1.7B` 是独立第三方混合精度转换版，包含约 4 GB 外部权重；模型来源、版本、分文件校验值见 [模型目录](models.json)。下载与推理分开，自动路由不读取这些实验候选。

```bash
python3 -m tools.plaud_asr.prepare_evaluation \
  --model sensevoice-small --model qwen3-asr-0.6b --model qwen3-asr-1.7b
python3 -m tools.plaud_asr.evaluate \
  --chinese-source-key '<中文归档键>' --medium-run-id '<同一录音的 medium 运行键>' \
  --candidate sensevoice-small --candidate qwen3-asr-0.6b --candidate qwen3-asr-1.7b
```

可指定候选子集。三款候选共用原音和有声切片，单进程顺序运行；`medium` 保留其原来独立的切片和解码设置。SenseVoice 固定中文提示，Qwen 保持原始识别，由输出看是否漏字或误转写。本轮不是混语测试。`1.7B` 开始前检查至少 6 GiB 主机可用内存，这是试点门槛，不是模型的实测内存需求。

## 后台自动转写

`plaud_sync` 每 15 分钟检查下载，独立的 `plaud_asr` 每 15 分钟检查本机归档。转写等待下载完成；两个检查周期不代表录完 15 分钟内一定出稿。只处理首次启用后录制并成功归档的 Plaud 音频，不回填旧录音。调度错过时由下一轮继续扫描，不等于丢弃录音。

Tiny 在录音不同位置取样；至少两个有声窗都以足够分数支持普通话、没有冲突，才优先用 SenseVoice，否则用 Whisper `medium`。SenseVoice 执行失败或没有转出有声内容时，当前分段走本机 `medium`。Tiny 取样不保证发现短暂换语，英语和混语没有独立准入模型。规则和阈值见 [`background_routing.json`](background_routing.json)。实验模型不参加后台。

不限制整份录音的时长。后台把已校验原音流式解码为可重建的本地缓存，优先在停顿附近划分约 90 秒的工作段。连续讲话时可能硬切，系统会记录该边界；这不代表分段处不会出现识别误差。每段按原音坐标写检查点，失败退避，从未完成的段继续。每轮最多处理一份录音的四段，和手动转写共用一个锁；长录音可能需要多个调度周期。推理过程中禁止网络外连，不上传录音或结果，也不入搜索索引、摘要或长期记忆。

```bash
# 检查依赖、权重和断网条件，不处理录音
.venv/bin/python -m tools.plaud_asr.deploy_background
# 经授权首次安装：只追加一个任务，热加载并读回，失败恢复原配置
.venv/bin/python -m tools.plaud_asr.deploy_background --apply
# 查看计数或暂停；暂停不影响 Plaud 下载，也不清除检查点
python3 -m tools.plaud_asr.background status
python3 -m tools.plaud_asr.background pause
# 恢复已安装的任务，保留原始启用时间与进度
python3 -m tools.plaud_asr.background enable
```

后台结果位于 `contexts/memory/plaud/asr/background/runs/<归档键>/`。`chunk-*.json` 是逐段检查点；有完成回执后，双击 `review.html` 可从时间位置回听，`transcript.json` 保存原始模型输出。进度和回执留本机，可重建的 PCM 缓存放在备份已排除的 `.cache`，正常完成后删除。暂停允许当前推理块收尾，不强制终止进程。

## 手动全文搜索

在仓库根目录的**本机终端**执行，下列命令不调用模型或网络，不新增调度，不访问聊天索引：

```bash
# 可选：只核验并返回计数，不创建索引
python3 -m tools.plaud_asr.search refresh --check
# 增量刷新独立的 SQLite 全文索引
python3 -m tools.plaud_asr.search refresh
# 交互输入查询词，不回显、不把查询词放进命令历史
python3 -m tools.plaud_asr.search query
```

搜索是单个转写片段内的字面包含查询，支持中文一字、两字词及德语大小写（含 `ß`/`SS`），不做语义扩展或跨段拼接。默认最多返回 30 条，按录音时间从新到旧；可用 `query --limit 50` 调整。用本机浏览器打开命令给出的 `file:` 链接。每条命中列出原音时间范围、时间粒度、录音标识、归档键及转写版本（完成回执的 SHA-256）。优先用结果内的播放器；若浏览器不支持原音时间链接，打开转写回听页，点同一时间。时间指片段，不是命中词的逐字位置。

刷新只读取 `asr/background/runs/` 中有正式完成回执的版本，沿用首次启用时间，同时核验录制时间、归档接收时间、原音、转写、回听页及片段时间。已有版本每次刷新仍复验，但不重复写入；失去校验的版本从派生索引移除。`eligible` 是通过的版本数，`pending` 是后台目录中尚无完成回执的任务数，`outside_window` 是不在启用窗口内的版本数，`rejected` 是校验失败数。查询只看上次已提交的索引；有新出稿、源文件变动或恢复备份后先刷新。旧录音、未发布检查点、手动转写和试验结果不入索引。

明文索引和最近一次查询的结果页保存在 `contexts/memory/plaud/.cache/search/`（目录 `0700`，文件 `0600`）。查询不打印原文，也不把查询词写进结果页；每次查询替换上一次的结果页。仅在自己的本机终端与浏览器中使用，不通过模型工具打开结果页，不把页面、逐字稿或命中片段发给模型。该缓存受 Git 忽略及现有备份的 `.cache` 排除规则保护，恢复时可重建；原音、转写及回执的既有备份范围不变。

合成验收（Python 3.11+，SQLite FTS5 trigram；原音定位测试另用现有 `libsndfile`）：

```bash
python3 -m unittest discover -s tools/plaud_asr/tests -v
```

## 手动说话人分离

在本机按需处理一份已通过上述全文索引准入校验的后台录音。分离直接听原音，保留独立说话段，不改写逐字稿或索引。`SPEAKER_01`、`SPEAKER_02` 仅在这一份录音的这一次分离中有效：不是姓名或身份，不跨录音比较，不保存声纹向量。时间段允许重叠；漏检、短话轮及多人重叠仍需要回听复核。该入口不分离出单独的音轨。

```bash
# 本机初次准备或重建时执行：只下载和验证公开权重，不读音频
python3 -m tools.plaud_asr.diarization prepare
# 确认本机权重、运行环境和断网条件，不读音频
python3 -m tools.plaud_asr.diarization check
# 仅核验并返回计数
python3 -m tools.plaud_asr.diarization status
# 用后台完成结果目录的 64 位归档键指定一份录音
python3 -m tools.plaud_asr.diarization run --source-key '<归档键>'
```

使用现有 Sherpa ONNX CPU 环境（`asr/evaluation/.venv`）和独立校验的 [pyannote 分段及 3D-Speaker CampPlus 权重](diarization_models.json)。推理运行于禁止创建网络连接的子进程；分离所需声学特征只在内存中使用，与聊天或语义检索的 Embedding 无关。手动试点最多处理一小时录音，整段处理，不截断或分块拼接标签；更长录音拒绝，不影响后台 ASR 的时长规则。开始前检查可用内存，与 ASR 共用互斥锁；若忙则稍后重试，不新增或改动任何调度。

`contexts/memory/plaud/diarization/runs/<运行键>/` 单独保存 `turns.json`、可按原音时间回听的 `review.html`、绑定原音哈希、转写版本和模型版本的 `receipt.json`。相同输入复用已校验结果，不覆盖旧版本；失败不发布结果。结果沿用私有资料的本机外置盘加密备份范围，可重建的权重位于现有备份排除的 `.cache` 内。不要用模型工具打开真实结果页或原始资料。

合成验收包含两种本机合成声音交替的 A/B/A 录音。已准备权重的机器可用本机 `libsndfile` 和 Flite 的 SLT/RMS 合成声音重跑（不读取真实录音）：

```bash
PLAUD_DIARIZATION_MODEL_TEST=1 python3 -m unittest discover -s tools/plaud_asr/tests -v
```

摘要 → 待办提取 → 项目纪要 → Observer 仍未启用。摘要、待办及纪要须保留证据与原音时间。现有 Observer 使用云端模型，聊天授权不覆盖 Plaud；接入前须另定允许的数据范围和处理方式。
