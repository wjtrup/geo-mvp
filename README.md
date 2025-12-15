# GEO（生成式引擎优化）分析与优化工具 - MVP

本项目是一个可运行的 GEO（Generative Engine Optimization）分析与优化工具 MVP：输入 URL，抓取网页并输出面向“答案引擎/大模型引用与总结”的启发式诊断、评分与优化建议。

## 功能

- 网页抓取（支持重定向）
- 基础 SEO/元信息解析（title/description/canonical/robots）
- 标题层级与内容结构检查（H1/H2/H3、段落/列表比例）
- 结构化数据检测（JSON-LD，识别 FAQPage/HowTo/Article/Organization 等）
- GEO 启发式评分与建议
  - 可引用性（是否有定义句、数据点、可摘录段落）
  - FAQ 友好度（Q/A 形态、是否具备 FAQ Schema）
  - E-E-A-T 信号（作者、发布日期、引用/外链等）
  - 可读性与信息密度（字数、段落长度、列表占比）
- Web UI（表单输入 + 报告展示 + JSON 导出）

## 运行

1. 安装依赖

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

2. 启动服务

```powershell
uvicorn app.main:app --reload --port 8000
```

3. 打开页面

- http://127.0.0.1:8000

## 使用提示

- 如果目标站点启用了强反爬策略，可能返回 403/验证码，此时可尝试换一个 URL 或在代码中补充代理/登录等能力。
- 本 MVP 使用启发式规则，不替代人工策略与实验。建议将输出建议用于内容模板迭代与 A/B 测试。
