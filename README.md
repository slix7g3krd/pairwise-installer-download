# pairwise-installer-download

## 领域

应用开发

## 主题

安装包下载与校验

## 说明

下载按断点续传、完成按哈希校验、路径按安装器读取。

## 目录

- `desktop/__init__.py`
- `desktop/installer.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_installer.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
