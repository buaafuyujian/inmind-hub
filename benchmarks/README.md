# 性能基准

## 上传扫描

```bash
python benchmarks/upload_scan.py --files 100 --size-mib 1 --workers 4 --repeat 3
```

脚本在临时目录生成确定性数据集，比较逐文件 SHA-256 的串行与 `ThreadPoolExecutor`
有界并行耗时，校验两种结果一致，并输出 JSON。结束后自动删除数据，不访问网络。

连续重复主要测量操作系统温缓存；评估冷磁盘时应在隔离环境使用更大的数据集，并记录
CPU、磁盘、Python 和操作系统。至少收集 Windows/Linux、SSD/高延迟磁盘结果后，再决定是否
修改生产扫描策略。单次 speedup 不应直接转化为默认 `max_workers`。
