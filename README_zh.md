# Paper Factory Lab (`pflab`)

[English](README.md) | [中文文档](README_zh.md)

**Paper Factory Lab (`pflab`)** 是一个轻量级、确定性优先的实证论文工程流水线框架。核心理念只有一条：**让大模型审逻辑与措辞，绝不让大模型猜数字，也绝不放行未经核验的表格与参考文献。**

本项目受 [nwilmers/paper_factory](https://github.com/nwilmers/paper_factory) 启发并从第一性原理独立重构，提供四大核心能力：

1. **PDF 与 Word 双格式单元格级强绑定核验**：通过单一声明式配置 `study_spec.json` 自动从统计产出 CSV 注入 LaTeX 表格，并在编译生成的 PDF 与 DOCX 中逐表、逐行、逐格核对每个数值（实测 28 项错位/串表/偏移 1%/伪造数字测试中，拦截率从原版松散匹配的 **0/28** 提升至 **28/28**）。
2. **参考文献双向防幻觉门禁**：内置 `xelatex → bibtex → xelatex × 2` 与 Pandoc `--citeproc` 编译链，强制校验正文引用与 `.bib` 双向一一对应（零未定义引用、零未引用冗余条目）、`citation_manifest.json` DOI/官网核验清单，以及成品 PDF/DOCX 零 `[?]`/`??` 未解析残渣。
3. **三层内容寻址 DAG 缓存**：`compute → chart → delivery` 按输入/输出 SHA-256 分层缓存——改正文只重编译不重跑估计与画图，改数据或脚本自动级联失效重跑（全层热跑提速 **13×–17×**）。
4. **无状态 HTTP 多模型并发双审与账本**：通过标准 `pflab.toml` 接入任意 OpenAI-compatible 端点（DeepSeek、Kimi、OpenAI、本地 Ollama/vLLM 等），按阶段分级配置 `reasoning_effort`，对 HTTP 502/503/504 有限次重试并记账，对 401/403/429 严格熔断；原始数据全程留在本机，仅外发脱敏摘要。

---

## 三分钟快速上手

```bash
# 1. 安装
python3 -m venv .venv && source .venv/bin/activate
pip install -e .

# 2. 环境自检（检测 xelatex / bibtex / pandoc / 跨平台中文字体）
pflab doctor

# 3. 运行内置纯合成示例（完整 PDF + DOCX + 表格与参考文献核验）
pflab run examples/demo_study
pflab run examples/demo_study   # 第二次运行体验三层缓存命中

# 4. 一键初始化你自己的研究项目（支持中文/英文模板）
pflab init my_study --lang zh
pflab run my_study
pflab audit my_study
pflab verify-refs examples/demo_study --write   # Crossref + OpenAlex 双源 DOI 防幻觉与撤稿核验
```

### 配置多模型独立双审（可选）

```bash
cp pflab.example.toml pflab.toml
export DEEPSEEK_API_KEY="你的密钥"
export KIMI_API_KEY="你的密钥"
pflab review my_study --left deepseek --right kimi
pflab ledger
```

---

## 运行测试与离线黄金评测

```bash
PYTHONPATH=src:tests python3 -B -m unittest discover -s tests -v
PYTHONPATH=src python3 -B tests/eval_suite.py
```

## 许可协议

MIT License，详见 [LICENSE](LICENSE)。
