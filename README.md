# pairwise-autosave-conflict

## 领域

应用开发

## 主题

自动保存与外部修改冲突

## 说明

保存按差异合并、冲突按版本、草稿按增量。

## 目录

- `desktop/__init__.py`
- `desktop/autosave.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_autosave.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
