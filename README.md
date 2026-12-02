# pairwise-breakpoint-jitter

## 领域

应用开发

## 主题

响应式断点抖动

## 说明

断点按内容区宽度、重排按帧节流、抖动按滞回区间。

## 目录

- `desktop/__init__.py`
- `desktop/breakpoints.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_breakpoints.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
