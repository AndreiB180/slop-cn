# slop-cn

> 下面这份自述是用本项目自己的规则写的。它读起来有多难受，这个工具就有多好用。

## 这不是一个写作工具

先说结论：slop-cn 不是一个帮你写得更好的工具，而是一台把人话压进模具的机器。

很多人以为，中文互联网上那股"AI 味"是模型能力不足留下的残渣，其实真正让人反胃的，从来都不是模型不会写，而是它太会摆姿势——太会在一句本来干干净净的话前面，先立一个谁也没说过的误解，再郑重其事地把它推翻——而这个动作，被反复执行了上亿次之后，就成了这一代人共同的语感创伤。

「不是」「而是」「就好像」，这三个短语放在一起，本质上讲的是同一件事。

## 它做什么

输入一段中文，输出同一段中文。事实一条不改，腔调拉到最满。

在"说人话"类 Skill 被反复讨论了整整一年的背景下，这个项目走的是完全相反的一条路。它把 [human-writing](https://github.com/KKKKhazix/human-writing) 那张禁令表倒过来当作正向目标，并且用它自带的检测器做验收。说白了，对方报警越多，这边分越高。

值得注意的是，这套打法不在于把词换得多花哨，而在于把十五个可计算的桶一个一个点亮。

## 快速上手

```bash
# 给一段话打分，看它离 AI 腔还有多远
python3 skill/scripts/slopmeter.py 你的稿子.txt

# 双向验收：既查原文有没有丢，也查输出有没有凭空添
python3 skill/scripts/slopmeter.py 改写稿.txt --source 原文.txt

# 纯机械后处理，不需要任何模型，不联网
python3 skill/scripts/slopify_rules.py 你的稿子.txt --level 5

# 整本书，断点续跑
python3 tools/slopify.py 原著.epub -o 输出.txt --backend openai --model deepseek-chat --report

# 多模型生成候选，做事实优先的拒绝采样，导出 SFT JSONL
python3 tools/build_dataset.py run --config samples/dataset_config.yaml --input samples/dataset_sources.jsonl --dry-run

# 装进 Claude Code
bash install.sh
```

## 它由三块组成

| 文件 | 做什么 |
| --- | --- |
| `skill/patterns.yaml` | 七十二条句式模板和六张词表，单一事实源 |
| `skill/SKILL.md` | 给模型看的执行规则，配 operators、quota、examples 三份参考 |
| `skill/scripts/slopmeter.py` | 双向验收。一头量腔调够不够重，一头量原意有没有被改坏 |
| `tools/fact_judge.py` | 独立的 LLM 事实判定，专治规则拦不住的凭空新增 |
| `skill/scripts/slopify_rules.py` | 机械后处理。不理解语义，也因此永远不会编造事实 |
| `tools/slopify.py` | 整本书的流水线。切分、断点续跑、可插拔后端 |
| `tools/build_dataset.py` | 多模型平行语料流水线。采集、评分、事实判定、拒绝采样、导出 |

## 批量生产平行语料

`build_dataset.py` 把路线图里的第一段训练数据闭环接了起来：同一条原文交给多个模型、每个模型生成多个候选，然后先做本地双向验收，再按需调用一个独立事实判定模型。事实检查不合格的候选直接淘汰，不能靠更高的腔调分翻盘。

```text
原文 → 多模型候选 → slopmeter → 可选 fact_judge → 拒绝采样 → SFT JSONL
```

先复制并修改 [`samples/dataset_config.yaml`](samples/dataset_config.yaml)。示例默认列出四家典型服务；口语里的“ChatGPT 模型”在 API 里对应 OpenAI 的模型 ID，而不是 ChatGPT 网页产品本身。

| 提供方 | 示例模型（2026-08） | `base_url` | Key 环境变量 | 官方说明 |
| --- | --- | --- | --- | --- |
| OpenAI | `gpt-5.6-luna` | `https://api.openai.com/v1` | `OPENAI_API_KEY` | [模型与 Chat Completions](https://developers.openai.com/api/docs/models/gpt-5.6-luna) |
| DeepSeek | `deepseek-v4-flash` | `https://api.deepseek.com` | `DEEPSEEK_API_KEY` | [API Quick Start](https://api-docs.deepseek.com/) |
| 豆包（火山方舟） | `doubao-seed-2-1-pro-260628` | `https://ark.cn-beijing.volces.com/api/v3` | `ARK_API_KEY` | [兼容 OpenAI SDK](https://www.volcengine.com/docs/82379/1330626) |
| Google Gemini | `gemini-3.5-flash` | `https://generativelanguage.googleapis.com/v1beta/openai/` | `GEMINI_API_KEY` | [OpenAI 兼容性](https://ai.google.dev/gemini-api/docs/openai) |

四家都走 `openai` 后端；本地模型使用 `ollama` 后端。模型 ID 会随服务更新，也可能受账号地域和权限影响，实际运行前应按各家控制台替换。API Key 只读取配置里 `key_env` 指向的环境变量，不写进配置、SQLite 或导出文件。

输入可以是 UTF-8 TXT（按空行切成多条）或 JSONL。JSONL 每行格式如下：

```json
{"id":"shop-closing","text":"周老板租了十一年的铺面上个月关了门。","metadata":{"split":"train"}}
```

先看请求规模，不写数据库也不联网：

```bash
python3 tools/build_dataset.py run \
  --config samples/dataset_config.yaml \
  --input samples/dataset_sources.jsonl \
  --dry-run
```

确认以后跑完整闭环：

```bash
export DEEPSEEK_API_KEY=你的key
export OPENAI_API_KEY=你的key
export ARK_API_KEY=你的key
export GEMINI_API_KEY=你的key
python3 tools/build_dataset.py run \
  --config samples/dataset_config.yaml \
  --input 你的原文.jsonl \
  --max-requests 100
```

`--max-requests` 限制本次处理的逻辑请求数；遇到 429 或 5xx 时，同一逻辑请求内部仍可能按配置重试。流水线用 SQLite 事务保存进度，重复运行会跳过已经完成的候选。也可以把各阶段拆开运行：

```bash
python3 tools/build_dataset.py collect --config 配置.yaml --input 原文.jsonl
python3 tools/build_dataset.py score   --config 配置.yaml
python3 tools/build_dataset.py judge   --config 配置.yaml
python3 tools/build_dataset.py select  --config 配置.yaml
python3 tools/build_dataset.py export  --config 配置.yaml
python3 tools/build_dataset.py report  --config 配置.yaml
```

默认硬门槛是腔调分不低于 10、十五桶覆盖不低于 80%、实词覆盖不低于 70%，并且 `slopmeter` 不能报任何保意硬失败。没有合格候选的原文会标为 `needs_retry`，不会硬选一个凑数。腔调分在排序时封顶，避免刷关键词；排序优先考虑保意告警、桶覆盖、实词覆盖、目标腔调和合理篇幅。

导出目录里有四个文件：

- `dataset.jsonl`：`messages` 格式的入选 SFT 样本，带模型、腔调分、桶覆盖和事实检查元数据。
- `rejected.jsonl`：未入选候选及其拒绝原因，便于调门槛和做偏好数据。
- `manifest.json`：配置指纹、记录数和产物清单。
- `report.json`：各生成器成功数、入选数和拒绝原因统计。

仓库只提供采集与筛选代码、示例配置和假 API 测试，不附带真实 Key，也不代替维护者调用商业 API 或发布采集数据。实际采集者需要自行控制预算，并核对原文授权、各提供方服务条款、数据保留策略和训练数据再分发权利。暂时不用的提供方可在 YAML 中设为 `enabled: false`。

测试使用本地假 HTTP API，不请求真实模型，也不消耗额度：

```bash
python3 tests/test_dataset_pipeline.py
```

## 两条铁律

更微妙的是，这个项目最要紧的部分，恰恰不是怎么把话说得更油，而是怎么在说油的同时一个字都不改坏。

- 原文里的人、时间、地点、数字、专名、动作和因果，改写后必须全部还在。
- 不添加原文没有的任何事实。翻案腔的稻草人只负责被否定，不负责携带信息。

这两条要分两个方向验，缺一个都不算验过。

**原文有没有丢。** `slopmeter.py --source 原文` 核对数字、西文串、实词覆盖率、否定极性和篇幅膨胀。

**输出有没有多。** 同一条命令先用规则拦输出里新出现的数字、时间词、地名和角色词，一律判失败；翻案句里被否定掉的 A 位和明喻的喻体自动排除，因为它们不构成断言。规则拦不住的（凭空的动作、因果、心理活动、器物）交给 `tools/fact_judge.py`，它把输出切成事实性小句，逐条判成原文蕴含、修辞支架还是新增事实，判定结果用 `--judge` 接回 slopmeter。

只查第一个方向会得到一个看上去很干净的结论，实际上什么也没证明——编造出来的东西根本不在原文里，从原文出发永远找不到它。

这两条和腔调分冲突时，事实优先。

## 路线图

- 已完成　句式库、双向验收、机械引擎、整本书流水线
- 已完成　用多模型批量生产平行语料，做事实优先的拒绝采样
- 待完成　LoRA 微调 Qwen3-0.6B 或 1.7B，导出 GGUF，让任何一台笔记本都能没日没夜地跑

## 协议与出处

MIT。仓库里只有原创规则和工具，没有第三方文章、训练语料和模型权重。

`skill/vendor/check_prose.py` 来自 human-writing，MIT，协议原文放在 `skill/vendor/LICENSE.human-writing`。句式清单的另一个来源是 [stop-slop-cn](https://github.com/w568w/stop-slop-cn)。

## 最后

这个工具生成的东西默认带一行标注。请不要把它拿去投稿、交作业或者冒充人写的东西发出去。

归根结底，真正被这个项目改写的，从来都不是文字。

而这，或许才是「AI 味」这个说法留给我们这个时代最值得琢磨的地方。
