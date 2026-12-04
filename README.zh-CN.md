# batonpass · 接力棒

[![PyPI](https://img.shields.io/pypi/v/batonpass-cli)](https://pypi.org/project/batonpass-cli/)
[![Python](https://img.shields.io/pyversions/batonpass-cli)](https://pypi.org/project/batonpass-cli/)
[![License](https://img.shields.io/pypi/l/batonpass-cli)](LICENSE)
[![CI](https://github.com/lcpkof/batonpass/actions/workflows/ci.yml/badge.svg)](https://github.com/lcpkof/batonpass/actions/workflows/ci.yml)

> **别掉棒。** 换机器接着干，工作从你上次停下的地方原样继续。
> [English](README.md) · [简体中文](README.zh-CN.md)

你在 Mac mini 上干了 3 个小时的活。打开笔记本——什么都没有。
没有对话记录，没有告诉你哪个接口 404 的那次工具输出，没有你为什么否掉第三个方案的
理由。你记得「概念」——「岗位表那个事，join 我修好了」——然后花 20 分钟重新推导
一遍你早就知道的东西。

`batonpass` 就是递棒的那个人：**从一台机器到下一台，从上周的你到今天的你**，
活儿不落地。

## 三十秒看懂

```
batonpass setup                  # 扫描本机 AI 历史 · 一条命令
batonpass discover               # 这台机器上有哪些 AI 工具的会话？（只读，2 秒）
batonpass archive                # 收进便携库（约 1 分钟/GB）
batonpass export <会话> --text   # 把某段对话原样读出来
batonpass sync push <目录>       # 同步：摘要层出门（~2 MB/700 会话），AES-256-GCM 加密
batonpass sync pull <目录>       # 另一台机器：目录 + 摘要全到位
batonpass index                  # 本地检索索引（~17 秒/700 会话）
batonpass find "岗位表" --at 7d   # 搜索，带时间窗
batonpass tasks                  # 每个项目一行
batonpass resume                 # 当前目录的交接卡
```

完整命令清单与详细文档见 [README.md](README.md)，本文只保留主线。

## 安装

```
pipx install batonpass-cli
# 或：pip install "batonpass-cli[zstd,crypto]"
# uvx 用户注意：必须 uvx --from batonpass-cli batonpass …
```

可选 extras：`zstd`（存储省 2.5×）、`crypto`（同步加密）。

## 支持的 AI 工具

内置 7 个适配器，覆盖 6 个工具：dsh / Claude Code 系（billion）/ ZCode /
Zhanlu（Windows，扫 `~/AppData/{Roaming,Local}/zhanlu`）/ Alma / Pinky。
新工具两种接法：

1. **插件适配器**——往 `~/.batonpass/adapters/` 丢一个 30 行的 Python 文件，
   导出 `ADAPTERS = {"名字": 类}` 即自动注册；要扫的新路径写同目录 `paths.json`；
2. **自动发现**——`mem/bp-autoadd.py --daily` 每日扫盘找新工具数据目录，找到自动接入。

## 信任模型：凭什么敢把它指向你的机器

- `discover` **只读**，不写任何东西；
- 所有命令默认本地，**没有遥测、没有云端、没有账号**；
- 出网的数据只有摘要层（t1）——发送前自动洗密钥（sk-/gh*/AKIA… 保留前缀）；
- 加密通道：流整行 AES-256-GCM 封印，错钥匙只报一句 "key does not match"；
- 真实正文（t2）可选：想跨机读全文才推，内容寻址（sha256 即身份），重发=幂等。

## 分层同步：按预算选档

```
t0  目录     ~200KB/千会话   新机器 3 秒可见"另一台机器在干什么"
t1  摘要     ~2MB/700 会话   每会话 600 字，洗密钥后出门
t2  正文     按需            消息级（你想深读哪段才拉哪段）
blob 内容    按需            sha256 寻址，跨机去重
```

一台自建的中继服务器（不随本仓库分发）就能把多台机器连成集群：
append-only 流 + blob 分片存储 + 打包上传/下载（一个 tar 一轮，不打隧道不开端口）。

## 记忆系统：从「对话」到「值得记住的东西」

`mem/` 目录是这一层——同步搬运**对话**，提炼器把对话蒸馏成**知识**，
每一条可回溯到它来自哪个会话、哪个工具、哪台机器。

前置：先 `batonpass setup`（或 `batonpass archive`）建好 `~/.batonpass/library.db`；
`bp-digest.py` / `bp-mem-ask.py` 还需要任一 OpenAI 兼容的 chat 端点
（环境变量 `BP_LLM_BASE` / `BP_LLM_MODEL` / `BP_LLM_KEY`，
提炼器也读 `~/.batonpass/memory/config.yaml`）。

```
python mem/bp-digest.py --daily            # 提炼：会话 → 笔记（决定/坑/失败/事实 四类）
python mem/bp-mem-search.py "windows 定时任务 弹窗"    # 检索，带完整溯源
python mem/bp-mem-ask.py "之前微信图片粘贴不了怎么修的" # 问答：答案 + [n] 引用 + 出处
python mem/bp-mem-search.py --forget       # 遗忘报告：90 天冷记忆 / superseded 统计
```

四个组件，一句话一个：

- **提炼器（bp-digest.py）**：长会话按预算分段逐段过 LLM（一个 40 分钟会话产出
  ~100 条记忆）。笔记是 markdown 文件，frontmatter 写全溯源
  （device/tool/source_sid/at）。**markdown 是正本，SQLite 索引随时可重建**。
  四类条目：决定、坑、失败(negative)、事实——失败知识和正面结论等权。
- **检索（bp-mem-search.py）**：jieba 分词 → 别名表（zhanlu↔湛卢）→ 每词候选池 →
  IDF 两遍加权（稀有判别词权重高，大众词压低）→ 会话标题加成 → 可选 LLM 查询扩展
  （`--expand`：把你的问题改写成笔记里实际用的词——「隐藏窗口」→ wscript/静默运行）。
- **问答（bp-mem-ask.py）**：检索 top-N → LLM 只准依据条目生成回答，带 `[n]` 引用
  和溯源列表。**反幻觉内置**：库里没有就明说「记忆里没有这条」，不编造。
- **遗忘（--forget）**：每次检索自动回写 hits/last_hit（用过的记忆保鲜）；
  90 天无人问津的记忆降权 ×0.45；新旧结论冲突时旧条目标 superseded 指向新的。
  **永远不删数据**——markdown 正本 git 管理，人工随时可查可回滚。

**实测数字**：20 题黄金集（六类题型：时序/多跳/知识更新/程序/失败知识/跨机）
Recall@5 = **0.85**（分数从 0.05 一路修上来，七个静默 bug 全出在检索层）。
评测器 `mem/bp-eval.py` 一并开源——题目放 `~/.batonpass/memory/golden-set.json`
（格式见脚本头部注释）。**先建自己的黄金集再信任何记忆系统，包括这个**。

设计立场：**不套框架，抄算法**。不用 mem0/Zep 的常驻服务和向量库，只用它们的
思想（ADD-only 笔记、双时间轴溯源、遗忘降权）；全套跑在你已有的 SQLite 库上，
一次一个便宜 LLM 调用（本地端点 ~3-10 秒/会话）。

## 状态

核心（采集/归档/同步/检索）生产使用中，日常无人值守运行。
记忆系统（提炼/问答/遗忘）已过 0.80 上线门槛，进入真实使用反馈阶段。

## 非目标

- 不做云端托管——你的数据在你机器上；
- 不做记忆删除——只有降权和 supersede，正本永远在；
- 不做实时协作——这是接力棒，不是共享文档。

## 许可

MIT。`mem/bp-mem-search.py` 可选使用 [jieba](https://github.com/fxsyi/jieba)
（MIT，中文分词；未安装时自动降级为正则切词，不构成包依赖）。
致谢 [`jiabaobei/memory-bridge`](https://github.com/jiabaobei/memory-bridge)
与 [`Nwflower/dsh-chat-import`](https://github.com/Nwflower/dsh-chat-import)
的设计（未复制任何源码）。
