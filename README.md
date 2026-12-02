# pairwise-launch-splash-ready

## 领域

应用开发

## 主题

启动白屏与首屏就绪

## 说明

启动图按就绪撤除、路由按首帧前解析、启动按单实例。

## 目录

- `mobile/__init__.py`
- `mobile/splash.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_splash.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
