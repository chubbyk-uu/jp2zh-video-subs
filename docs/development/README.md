# 开发与测试

[文档目录](../README.md) · [历史归档](../archive/README.md)

## 源码检查

先按源码安装准备依赖。修改 GUI 时使用 `requirements-gui.txt`。运行自动化测试时可使用 Qt offscreen，测试无需下载模型。[源码环境](../INSTALL.md)

```bash
python -m pip install -r requirements-dev.txt
QT_QPA_PLATFORM=offscreen python -m pytest -q
ruff check scripts tests
git diff --check
```

公共配置在 `pyproject.toml` 和 `.editorconfig`。GitHub Actions 运行 CPU 测试、Ruff、Shell 语法检查和 Qt 翻译目录校验。GPU 推理和 Windows 绿色包需在实际运行环境中另外验收。[CI 工作流](../../.github/workflows/ci.yml)

## 维护入口

- [GTX 16 空字幕问题跟踪](GTX16_EMPTY_SUBTITLES.md)（待实卡验证）
- [GUI 与 Windows 验收](GUI_TEST_PLAN.md)
- [按阶段队列设计、Windows 实测及恢复](STAGED_QUEUE_PLAN.md)
- [单步与评估工具](STAGE_TOOLS.md)
- [Windows 构建和发布脚本](../../packaging/windows/) · [最近发布说明](../../packaging/windows/RELEASE_NOTES.md)

提交时排除模型权重、私有素材、生成的字幕与日志、工作目录，以及本地规划笔记。[忽略规则](../../.gitignore)
