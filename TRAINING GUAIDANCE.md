# CFX 二维叶栅数据集 — 数据格式规格（训练代码开发用）

## 0. 前提与约束
- 原始数据体积约 100 GB 量级，不会传输给你。你只能依据本说明实现读取与训练代码。
- 本说明之外的任何结构（网格拓扑、单元连接、边界标签、算法内部量）均不存在，不要假设。
- 规格来源：数据由 CFX-Post Generic 导出生成，导出参数为
  Spatial Variables = Y,Z；Variable List = Pressure, Density, Velocity v, Velocity w, Mach Number
  Precision = 10；Separator = " "。导出后经列投影与行抽稀，最终为下方固定 7 列。

## 1. 数据集规模
| split | 算例数上限 |
|---|---|
| train | 100,000 |
| val   |  10,000 |
| test  |  20,000 |

每个算例 = 7 个 .dat 文件 = 9,483 行 = 约 0.89 MB。
100,000 算例约 87 GB。禁止一次性全部读入内存，必须逐算例流式处理。

## 2. 目录结构
<数据集根>/
├── CFX_dat/
│   ├── train/
│   │   ├── batgh_000001/G0000001/   ← 算例目录，存放 CFX 的 .def/.res/.out，
│   │   │                             训练代码不需要读，可以直接忽略
│   │   ├── batgh_000002/ ...
│   │   ├── domain1/G0000001.dat     ← ★ 真正的数据文件按 zone 平铺在这里
│   │   ├── domain3/
│   │   ├── main_blade_down/
│   │   ├── main_blade_inlet/
│   │   ├── main_blade_outlet/
│   │   ├── main_blade_skin/
│   │   └── main_blade_up/
│   ├── val/   （结构同 train）
│   └── test/  （结构同 test）
└── train_operating_conditions.csv
    val_operating_conditions.csv
    test_operating_conditions.csv

三个必须知道的点：
1. .dat 文件**不在**算例目录里，而在 split 根下按 zone 平铺。
   路径拼接公式：CFX_dat/{split}/{zone}/{case_id}.dat
   （注：上面目录树里的 "batgh_" 是笔误，实际为 "batch_"）
2. 因此只要给定 case_id，就能定位全部 7 个文件，不需要知道它属于哪个 batch。
3. batch 编号与 case_id 之间**没有**算术关系，若要遍历算例目录必须 glob "batch_*"，
   不要用 id 去推算 batch。

## 3. 算例 ID
格式：大写字母 G + 7 位十进制数字，定长 8 字符。
正则：^G\d{7}$        示例：G0086465
文件名去掉 ".dat" 即为 case_id，也是 CSV 中的 case_id。

## 4. 七个 zone 与固定行数
| zone | 行数 | 区域身份（按命名推断，仅供可视化/加权，不影响解析） |
|---|---|---|
| domain1 | 833 | 流体域 1 |
| domain3 | 833 | 流体域 3 |
| main_blade_down | 2193 | 叶片下表面（压力面） |
| main_blade_inlet | 357 | 叶片通道进口截面 |
| main_blade_outlet | 357 | 叶片通道出口截面 |
| main_blade_skin | 2717 | 叶片壁面 |
| main_blade_up | 2193 | 叶片上表面（吸力面） |
| **合计** | **9483** | 每算例 |

行数是**硬约束**：本流程产出的文件，每个 zone 的行数严格等于上表值。
若实测不等于表值，说明该文件异常（未抽稀的旧格式或被截断），按第 9 节处理。

## 5. 单个 .dat 文件的格式
- 纯文本 ASCII，行尾 "\n"
- 无表头、无注释、无空行、无缺失值、无 NaN/Inf
- 空格分隔，每行恰好 7 个浮点数
- 每行 = 一个网格节点（一个空间点）的一次定常解
- 数值为科学计数法，10 位有效数字，例：1.0947859846e-02
- 一个文件内所有行等宽（都是 7 列）
- 单位制：SI

## 6. 七列定义（顺序固定，不可重排）
| 列号 | 名称 | 含义 | 单位 | 典型量级 |
|---|---|---|---|---|
| 0 | y | 坐标分量 | m | 1e-2 ~ 2e-1 |
| 1 | z | 坐标分量 | m | 0 ~ 2e-1 |
| 2 | pressure | 静压 | Pa | ~1e5（约 9.8e4） |
| 3 | density | 密度 | kg/m3 | ~1.2 |
| 4 | v | 速度的 y 分量 | m/s | 10 ~ 100 |
| 5 | w | 速度的 z 分量 | m/s | 10 ~ 100 |
| 6 | mach | 局部马赫数 | 无量纲 | 0 ~ 1.5 |

重要：只有两列坐标 y、z，**没有 x**。整个计算域是 x = 0 平面上的二维网格，
x 方向为常数（实测该列恒为 0，故导出时已丢弃）。这是 2D 问题，不是 3D。
相应地，(v, w) 就是完整的二维速度矢量，没有遗漏分量。
若你的模型要求三分量速度，本数据集不提供。

## 7. 行顺序（关键陷阱）
- 行序是 CFX 导出的**原始节点顺序**：既不按 y 升序，也不按 z 升序，更不是栅格行主序。
- 因此**禁止**把行号当空间索引（例如 reshape 成 H×W 网格、或按行号取邻域）。
  必须用每行的 (y, z) 来确定空间位置。
- 同一文件重复读取时行序稳定，可用作一致性校验。

## 8. 跨算例的坐标（最容易出错的地方）
- 每个算例是独立的参数化几何（设计参数不同 → 重新生成网格），
  **坐标逐算例变化**：行数固定为 9483，但第 i 行的 (y,z) 在不同算例中不是同一个空间位置。
- 因此：行 i 不可跨算例对齐；禁止按行索引跨算例求 mean/std；
  归一化要么逐点/逐算例做，要么在统一的空间网格上重采样后再统计。
- 结论：这不是规则栅格数据，是**点云**。行数固定只是便于批处理，不代表固定网格。
- 数据集**不含**网格拓扑或单元连接，只有散点。若要喂给 U-Net 这类栅格网络，
  需自行定义目标网格并做插值（这是训练侧的工作，数据侧不提供）。

## 9. 完整性判定与必须忽略的文件
一个算例只有在 **7 个 zone 下都存在同名非空 {case_id}.dat** 时才算完整样本。
缺任意一个 zone → 丢弃整条样本，不要用部分 zone 拼接。
必须忽略（中断残留，内容可能被截断）：
- *.pending.dat
- *.dat.slimtmp
- 任何 0 字节文件

## 10. 配套设计参数表
位置：<数据集根>/{split}_operating_conditions.csv，编码 UTF-8 with BOM
列：case_id, Solidity, Metal1, Incidence, Mach
- case_id 与 .dat 文件名一致（如 G0086465）
- 每行一个算例，case_id 在单个 split 内唯一
- Solidity / Metal1 / Incidence / Mach 为标量设计参数，可直接作为条件输入
- 注意区分：CSV 里的 Mach 是**设计工况马赫数（标量）**&#8203;，
  .dat 第 7 列 mach 是**流场局部马赫数（每点一个值）**&#8203;，两者不是一回事，不要混用
- 若压缩包里没有这三个 CSV，则 Solidity/Metal1/Incidence 无法从 .dat 恢复；
  此时只能用 .dat 的 mach 场求平均近似工况，或把这三个参数置为常量占位

## 11. 参考读取实现
```python
import numpy as np
from pathlib import Path

ZONES = {
    'domain1': 833,          'domain3': 833,
    'main_blade_down': 2193, 'main_blade_inlet': 357,
    'main_blade_outlet': 357,'main_blade_skin': 2717,
    'main_blade_up': 2193,
}
NCOL = 7
Y, Z, P, RHO, V, W, MACH = range(7)

def load_case(root, split, cid):
    """返回 {zone: ndarray(n,7) float64}，按 zone 分开，不做拼接。"""
    out = {}
    for zone, n in ZONES.items():
        path = Path(root) / 'CFX_dat' / split / zone / f'{cid}.dat'
        # 快路径：一次读文本再切词，比 loadtxt 快数倍
        a = np.array(path.read_text().split(), dtype=np.float64).reshape(-1, NCOL)
        if a.shape != (n, NCOL):
            raise ValueError(f'{path}: got {a.shape}, expected {(n, NCOL)}')
        out[zone] = a
    return out
