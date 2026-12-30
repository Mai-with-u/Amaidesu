# 语音合成（TTS）

一句话形状：**TTS 是基础设施不是工具——装配期按配置单选一个引擎实例直接注入主播 Agent，发言队列串行播出；ToolRegistry 里零 TTS 条目。**

决策依据见 [ADR-007：TTS 作为配置驱动基础设施](../decisions/007-tts-infrastructure-pipeline.md)。

## 装配与接口

- 装配入口 `build_tts_infrastructure`（`src/modules/tts/assembly.py`）：读 `infra.toml` 的 `[tts]` 段，按 `provider` 单选构造引擎实例注入 StreamerAgent。
  未知的引擎名记错误并回退 `edge_tts`；构造失败降级为无 TTS（发言照常生成、只不上声，字幕择流随之切换）。
- 引擎契约 `TTSProvider`（`protocol.py`）：唯一业务入口是 `handle_speech(text, utterance_id)`——合成并播放，失败发布 `tts.utterance.failed`。
  首次调用前引擎自治完成 `setup()`（幂等），装配层不显式调它。
- 每引擎一个包（`backends/edge|gptsovits|voicebox|omni|minimax|openai|index_tts/`）。新增引擎 = 加包 + 工厂名单登记 + 配置 schema 引用，框架零改动。

## 七引擎

| 引擎 | 形态 | 连接目标 | 流式 | 预热 |
|------|------|---------|------|------|
| edge_tts | 微软云端免费 | 外网 | 否（整段合成后播放） | 无 |
| gptsovits | 本地 GPT-SoVITS api_v2 服务 | `host:port`（默认值见 `[tts.gptsovits]` 段，`core_schemas.py`） | 是（streaming_mode 0–3 档） | 有（合成一句"预热。"触发首次推理，日志「GPT-SoVITS 预热完成，首句合成已是热态」） |
| voicebox | 本地 HTTP 服务，音色 = `profile_id` 克隆 | 端口默认值见 `[tts.voicebox]` 段（`core_schemas.py`） | SSE 轮询 | 无 |
| omni_tts | 全模态大模型（经 LLM profile 调音频端点） | model.toml 档位指向的端点 | 否（全量收齐后播放） | 无 |
| minimax_tts | MiniMax 云端合成（T2A 接口，密钥段内自持） | `base_url`（默认国内站，国际站账号改官方域名同路径） | 是（SSE 分块 hex 音频，`bytes.fromhex` 解码即裸 PCM） | 无（云服务无冷启动惩罚） |
| openai_tts | OpenAI 官方语音合成（`/v1/audio/speech`，密钥段内自持） | `base_url`（默认官方端点，可整体替换为兼容网关） | 是（默认 `stream_format=sse` 事件流：每块 PCM 经 base64 装在 `speech.audio.delta` 事件里，逐块解码投递；响应非事件流时退化为裸 PCM 24kHz 字节流透传） | 无（云服务无冷启动惩罚） |
| index_tts | IndexTTS 本地服务（自建 FastAPI 常驻包装官方 Python API，脚本入库 `scripts/indextts_serve.py`；音色 = 服务端参考音频；情绪 = 主播情绪标签映射 8 维向量随句注入） | `host:port`（默认值见 `[tts.index_tts]` 段，`core_schemas.py`） | 是（按文本切段逐段推 PCM，`seg_tokens` 调小可提前首包；响应 = 44 字节 WAV 占位头 + 裸 PCM） | 有（合成一句"预热。"触发服务端说话人条件缓存，日志「IndexTTS 预热完成，首句合成已是热态」） |

edge 引擎依赖的 `edge-tts` 包按 LGPL-3.0 发布，与主线 MIT 不同许可，故声明为可选依赖：使用 edge 引擎需自装 `pip install '.[edge]'`。

> omni_tts 尚未经过实战调通验证；直播实战常用的是 edge_tts 与 gptsovits。minimax_tts 已过真机冒烟（密钥真实合成：流式 5 块、首块延迟约 0.5s），直播实战待用。
>
> openai_tts 与 omni_tts 同属"云端语音模型"但走不同端点。
> omni_tts 经 LLM 的 chat 模态音频输出（复用 model.toml 的 profile 与密钥），openai_tts 走专用 speech 端点，模型 / 音色 / 风格提示都是该端点自己的词表。
>
> openai_tts 的验证分两级：
>
> - 链路级用本地 aiohttp 服务冒充 speech 端点，跑通了真实 HTTP 请求、chunked 流式读取、SSE 事件切分、样本拼接、事件派发全链路（`tests/modules/tts/test_openai_client_http.py`）。
> - 真机级经自建 GPT-SoVITS 网关 + new-api 中转真实合成多次，两条通道对比过首字节：
>   `stream_format=audio` 时中转站把二进制 body 整体缓冲、首字节 15.7s（等于整句合成耗时），`stream_format=sse` 时逐行透传、首字节 1.9~2.6s，这也是引擎默认改走 sse 的原因。
>
> 仍未验证的部分：官方 api.openai.com 本身（没拿官方密钥冒烟）、音色听感、云端首块延迟——2s 级首块是后端本地 GPT-SoVITS 推理耗时，不代表云端表现。
>
> 事件 schema 按官方 `SpeechAudioDeltaEvent` 走：`type=speech.audio.delta`，base64 音频字段名是 `audio`（不是 Realtime API 的 `delta`）。
> 自建网关早期用 `delta`，客户端两个字段都认、两者皆空直接报错（避免 schema 不符时静默丢音频）。
> 错误事件 `speech.audio.error` 是网关自造扩展（官方只定义了 delta 与 done），形状兼容顶层 `message` 与嵌套 `error.message`。
>
> 该端点自身有生命周期风险：OpenAI 已把 tts-1 / tts-1-hd / gpt-4o-mini-tts 系列标记为弃用并于 2027-01-06 关停，官方引导新集成改走 Realtime API（不支持 `/v1/audio/speech`）。
> 关停前本引擎照常可用，届时需要换端点或换引擎。
> 另注意 tts-1 / tts-1-hd 不支持 `stream_format=sse`，用它们必须把 `stream_format` 改回 `audio`。

GSV 的服务部署、参考音频与多音字维护见 [GPT-SoVITS 语音服务部署](../guides/gptsovits.md)。IndexTTS 的服务部署、显存与速度预期见 [IndexTTS 语音服务部署](../guides/indextts.md)。

## 播放链

```
Replier 产出 speech
  → SpeechDispatcher 生成 utterance_id（utt_<毫秒时间戳>_<序号>）
  → UtteranceQueue（按优先级串行调度，单 worker、同级先来先播；入队即返回，不阻塞决策循环）
  → 引擎合成 + 声卡播放
```

- 队列满丢优先级最低里最旧的一条；新条目自身优先级最低且全队都比它急时直接丢弃新来的。单句有渲染超时；中途取消时引擎截断声卡流防止残留声音。
- `wait_playback` 开启时"发言等播放"：等当前句播完再推进思考，防止台词积压；带超时上限，超时放行不丢话。
- 段间预取（两段式合成-播放接口，能力协议 `SpeechPrefetch`，装配侧按成员存在性探测）：具备该能力的引擎由队列在上一段播放期间对下一段调用预取，预取请求等上一段合成流结束（EOS，单并发推理机的槽位忙到 EOS）后才发起，在上一段播放的收尾窗口内攒音频（预取深度 1，音频攒在起播门控的门内，门不开；播不出去的预取随条目一并作废断流）；前段播完立即放行起播，把段间接缝压到句间停顿量级。播放始终串行——预取只提前合成，不提前出声；不具备该能力的引擎自动回退串行路径，行为不变。事件时序的变化见[语音播放链时序契约](event-system.md#语音播放链时序契约)。
- 生命周期事件由 TTS 域自己发布（`utterance_id` 全链关联），是**终点广播**——消费者不得据此触发新决策（防环）：
  - `tts.utterance.started`（发声开始；流式引擎在合成前发布，预取路径在获得播放许可时发布）/ `finished`（播完）/ `failed`（合成或播放失败）
  - `tts.utterance.playback_started`（首个音频块写进声卡，真正出声；播放路径分接发布，分接未挂时缺席——消费方自带兜底）
  - `tts.utterance.sentence_boundary`（播放音频中检出的静音间隙，字幕切段的优先信号）
  - `tts.utterance.dropped`（这句确知没送到观众面前——关停清队、停机拒收、段落插断、过期作废，且未出过字幕）
- 字幕跟随 `tts.utterance.*` 生命周期事件分段上屏（出声前不出字），见[字幕](subtitle.md)。

## 流式起播门控

`openai_tts` 的流式音频先进入共享的 `StreamingPlaybackController`（`src/modules/tts/streaming_playback.py`），由它决定何时把 PCM 交给播放器；播放器预缓冲设为 0，放行时把已攒 PCM 合并成一批写入，后续块继续流式写入。播放器仍负责环形缓冲、欠载补零、恢复与取消。

- 模式：`none`（首块即播）、`fixed`（攒够 `fixed_prebuffer_ms` 或到 EOS）、`adaptive`（按文本单位与标点停顿、历史时长/首包/RTF、当前句时间窗口生成速度动态预测起播）、`full`（等 EOS）。
- `adaptive` 起播条件为 `当前缓冲 ≥ max(0, 剩余音频 × (预测 RTF − 1)) + 安全余量`；预测对时长与 RTF 乘保守系数，生成速度按时间窗口估算，不依赖单个 HTTP 块间隔。历史按是否带 `instructions` 分开维护。
- 到达 `max_wait_ms` 仍不满足时按 `degrade_policy` 处理并记录日志：`start_now`（立即开口，可能欠载）、`wait_full`（等整句生成完再播）、`fail`（放弃本句走失败事件）。重试沿用同一请求起点与最大等待，不重置用户可感知等待。
- 每句结算日志与 `get_stats()` 记录实际开口延迟（Provider 请求起算与入队起算）、RTF、欠载次数/时长、预测误差与降级状态；声卡流真正开播通过音频管理器的可选开播回调获取。

## 口型分接

播放器把合成音频复制递入 AudioSink（`src/modules/audio/sink.py`），虚拟形象域的共享口型分析器消费同一份流。

协议中性，TTS 域不知道 avatar 的存在（见 [ADR-024：口型帧级通道](../decisions/024-lipsync-frame-channel.md)）。

## 配置入口

`infra.toml` 的 `[tts]`：`enabled` 总开关、`provider` 单选、队列与超时参数、`wait_playback`，以及七个引擎同名子段。

引擎子段要点：gptsovits 的合成调参；omni 的 `llm_profile` 与必填 `voice`；minimax 的 `api_key`/`group_id`/`voice_id`；
openai 的 `api_key`/`model`/`voice`/`instructions`/`stream_format`；index_tts 的 `host`/`port`/`seg_tokens`/`emo_vector` 等。
每个引擎子段都有 `playback` 子段（句间缓冲下限对所有引擎生效；起播门控诸项仅 openai_tts 的流式控制器消费）。
键全集以 `core_schemas.py` 的 TTS schema 为准。

## 相关决策

- [ADR-007：TTS 作为配置驱动基础设施](../decisions/007-tts-infrastructure-pipeline.md)
- [ADR-024：口型帧级通道（AudioSink 分接）](../decisions/024-lipsync-frame-channel.md)
