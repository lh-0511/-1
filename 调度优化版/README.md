# 干线集装网络滚动调度

本目录包含联合优化版的调度代码、对照方案和测试。进入本目录后运行下面的命令。仓库根目录原有的脚本可以单独使用。

## 环境与输入

推荐 Python 3.12，求解器版本见 [requirements.txt](requirements.txt)。在 PowerShell 中可使用虚拟环境。

~~~powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
~~~

请在本地的 `数据/` 目录准备获准使用的 30 天滚动算例 CSV 及成本与车型参数表，保持原始文件名。运行单档只需相应档位的预测文件。也可以通过 `--数据` 指定外部目录。此目录不包含原始数据和回放结果。

## 回放和复核

~~~powershell
.\.venv\Scripts\python.exe 运行新版.py --方案 联合优化 --误差 20 --输出 结果
.\.venv\Scripts\python.exe 复核联合方案.py 结果/联合优化/20档
.\.venv\Scripts\python.exe 运行新版.py --方案 联合优化禁调 --误差 20 --输出 结果
.\.venv\Scripts\python.exe 汇总结果.py --结果 结果
~~~

`联合优化` 沿用既有滚动估计，联合求解减班、串点、轮休和跨中心调拨。`原始预测优化` 直接使用各提前期已发布的预测。未指定方案时会使用原有的 `完整模型`。同一方案和档位重新运行时请选新的输出目录。

查看 [滚动决策](调度/滚动决策.py)、[减班比选](调度/减班比选.py)、[串点比选](调度/串点比选.py) 和 [车队求解](调度/七日车队.py)。调拨诊断逐方向列出调出损失、调入节省及空驶费。多日车队模型决定是否实际调拨。

## 测试

不需要正式数据的部分测试可以单独运行。

~~~powershell
.\.venv\Scripts\python.exe -m unittest tests.test_车队下界 tests.test_调拨诊断 tests.test_联合优化.EnhancedQuotes -v
~~~

在本目录备齐三档数据后，运行 `python -m unittest discover -v` 做完整测试。对比旧版时，`优化对照.py` 的 `--原结果` 参数需要指向已有的旧版实验结果目录。
