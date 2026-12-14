# Personal Agent 本地性能评测

在源码仓库安装开发依赖，启动本机 Ollama 服务，使用 `ollama list` 确认模型已下载。默认模型为 `qwen3.5:4b`，也可通过 `--model` 指定完整标签。脚本仅访问 `127.0.0.1:11434`，拒绝带远端标记的模型和 HTTP 重定向。两组共享模型、上下文长度、随机种子和温度。程序记录模型标签、摘要、Ollama 版本、每次请求的用量及延迟。每次运行请选一个新输出目录。

## 会话折叠

```powershell
.\.venv\Scripts\python.exe -X utf8 -B -m scripts.benchmark_agent memory --output .personal/performance/memory-01
```

12 份自编历史各运行两遍，开关顺序按样本交替。两组的初始历史、四道接续问题和固定过渡回复一致。开启组沿用项目的自动触发判定、三层记忆生成、持久化和上下文注入。评分逐项精确匹配工单号、文件路径、操作限制和负责人。四项全对才记为整项通过。`report.json` 记录每项答案、折叠成功次数、失败和用量，折叠摘要请求也计入总量。请求统计缺失时，对应的 token 合计显示为 `null`。

只有同一组会话逐一配对、全部作答、开启组每次会话都实际完成折叠且没有折叠错误，才会汇总节省比例。比例按关闭组与开启组的输入 token 差值除以关闭组输入 token 计算。统计缺失、分母为零或运行中断时显示 `null`。

这是受控的字段保留和成本实验。固定过渡回复抑制上一题答案对下一题的影响。结果适用于当前模型、这些合成会话及此折叠阈值。

## CI 修复

```powershell
.\.venv\Scripts\python.exe -X utf8 -B -m scripts.benchmark_agent repair --output .personal/performance/repair-01
```

内置套件有四个自编用例，涵盖两例可完整修复、一例部分可修、一例缺少外部依据。单次基线预读公开报告和源码后生成候选，公开输入合计最多 18,000 个字符，单行最多 11,000 个字符。Agent 组通过只读工具查找证据，再调用同一结构化输出与候选校验流程。两组输出上限都是每次请求 2,048 token。单次基线调用一次，Agent 每例最多调用八次，所以同时报告完整修复数、请求数、实际 token 和时长。模型加载与缓存可能影响延迟，记录保留了服务端分项统计。`--suite` 可载入同格式的新样本，每份清单最多十例。

只对已审阅且可信的工程运行测试，pytest 会在本机执行项目代码。测试目录的副本仍可访问系统资源。内置清单见[样本套件](../tests/fixtures/repair-eval/suite.json)。

诊断生成 `single-pass` 和 `agent` 两个子目录。分别打开各组的 `report.json`，根据 `rows` 中的 `case_id` 查阅 `cases/<case_id>/diagnosis/proposal.diff` 和同目录的 `candidate-source/`。每个同意复验的候选需填写以下三个字段。

| 字段 | 填写方式 |
| --- | --- |
| `case_id` | 对应组的样本 ID |
| `proposal_sha256` | 从同组报告复制已审阅差异的完整指纹 |
| `note` | 记录实际审阅过的内容和允许执行的测试 |

将每组记录分别保存为 JSON 数组，放在运行目录下的 `single-pass-reviews.json` 与 `agent-reviews.json`。无候选时写 `[]`。仍有待审阅的候选时，汇总会停止。完成审阅后执行复验与汇总。

```powershell
$run = '.personal/performance/repair-01'
.\task.cmd repair-eval verify --run-dir "$run/single-pass" --reviews "$run/single-pass-reviews.json" --output-dir "$run/verified-single-pass"
.\task.cmd repair-eval verify --run-dir "$run/agent" --reviews "$run/agent-reviews.json" --output-dir "$run/verified-agent"
.\.venv\Scripts\python.exe -X utf8 -B -m scripts.benchmark_agent compare-repair --run "$run" --baseline-verification "$run/verified-single-pass" --agent-verification "$run/verified-agent" --output "$run/comparison"
```

汇总核对两组冻结输入、样本顺序、原诊断、审阅记录和实际复验结果。重复样本、缺项或结论与测试记录不符都会阻止汇总。完整修复要求原失败通过、原有行为保留且独立回归通过。公开全过后的回归用例单列。对内置的两例证据不足样本，汇总逐项核对缺失信息声明和最终行为。两例可完整修复的样本构成完整修复率分母。自编四例用于试跑，扩大样本后才能评估泛化。

## 离线验收

```powershell
.\.venv\Scripts\python.exe -X utf8 -B -m unittest discover -s tests -p "test_benchmark_agent.py"
```

固定响应测试覆盖真实 pytest 复验、独立回归拦截、会话摘要用量计入和 Ollama 工具消息转换。只有实际运行本机模型后，才能据此讨论模型表现。
