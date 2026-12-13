# 训练数据审计报告（TRAINING_DATA_AUDIT）

> 状态：**195k 真实数据规格（用户确认）+ 本机 1891 例 demo 实测审计**  
> 日期：2026-11-30  
> 方法：只读解析 + manifest 全量结构检查 + 抽样数值扫描；不修改任何原始 `.dat`。  
> 说明：195k 原始数据约 100 GB，按约定未复制到开发机；代码完全按真实数据规格实现。
> 原始机读证据（demo 样例）：`dataset/audit/training_data_audit.json`、
> `docs/TRAINING_DATA_AUDIT.generated.md`。

---

## 0-A. 用户确认的决策（2026-11-30）

```text
数据真实性    用户明确确认：训练数据由本项目生成，可直接作为训练依据
7 列顺序      用户确认固定为 y z p rho v w mach，从未打乱（配置 file_schema: cfx7）
目标预测量    局部马赫数 mach（单通道）——默认 output_fields = [mach]
学习对象      学习“几何参数 + 入口工况(Incidence, Mach) -> 局部 Mach 场”的映射，
              不输入 case_id / sobol_index，不做“按算例编号直接对应”的查表式学习
划分          候选 195k（150k/15k/30k）；HPC 实际交付 130k = 100k/10k/20k（10:1:2）
工况          所有 Incidence/Mach 作为输入全部进入训练，不做工况留出
样本身份      (split, case_id)；三个 split 的 case_id 都从 G0000001 开始（独立 Sobol 组）
运行环境      conda 环境 ai4s（脚本默认 CONDA_ENV=ai4s）
```

---

## 0. 结论摘要

```text
本机可访问 demo（1891 例）
  结构完整          1891/1891 例，每例 7 个 zone 全部存在且非空
  行数约束          833/833/2193/357/357/2717/2193 = 9483，逐例严格一致
  文件 schema       8 列：y z rho p tke vy vz mut（cfx8）
  NaN / Inf         抽样 45 例、3,413,880 个数值：0 个非有限值
  坐标              逐算例变化（行号不可当空间索引）
  输入参数          6 个：Xthick, Tmax, Metal2, Solidity, Incidence, Mach
  数据划分          demo 本身无官方划分；使用显式 DEVELOPMENT_ONLY 划分文件
  点云模型          可直接使用
  U-Net/FNO         需要训练侧栅格化适配器（已实现；覆盖率由 prepare 实测）
  目标预测量        mach（单通道，用户决策，默认 output_fields=[mach]）

195k 真实数据（用户确认真实数据；开发机未保存原始文件）
  格式              7 列：y z pressure density v w mach（cfx7，顺序固定）
  声明路径          CFX_dat/{split}/{zone}/{case_id}.dat，case_id = G\d{7}
  输入参数          13 个（11 几何 + Incidence + Mach），见仓库内
                    dataset/operating_conditions/*.csv（14 列 = case_id + 13 参数）
  划分              候选 150,000/15,000/30,000；实际交付 100,000/10,000/20,000 = 10:1:2
  目标场            mach（单通道）
  本机预检          在数据所在机器运行 audit 自动核对（例行步骤，无需补材料）
```

**关于 `audit`**：启动训练前运行一次 `audit` 是例行预检（自动统计数量、schema、
NaN、比例、工况覆盖），不需要你额外提供材料；它不是对数据真实性的质疑。

---

## 1. 审计方法与复现命令

```bash
# 1) 只读审计（不写文件）
python -m training.cli audit --config configs/training/demo_primary_data.yaml

# 2) 写机读 JSON + Markdown（本次报告使用的命令）
python -m training.cli audit --config configs/training/demo_primary_data.yaml \
    --sample-size 15 --write
```

审计分两层：

- **结构层（全量）**：manifest 枚举每个 split 的 case id，检查 7 个 zone 文件是否
  存在、是否 0 字节、`.pending.dat` / `.dat.slimtmp` 是否被排除。
- **数值层（分层抽样）**：每个 split 均匀抽 15 例，读取全部 7 个 zone，统计
  行数、列数、NaN/Inf、每列 min/max、每 zone 坐标范围、跨算例坐标是否变化。

---

## 2. 本机 demo（1891 例）实测结果

### 2.1 数量与划分

demo 目录 `primary_data/` 只有一份数据、没有官方 train/val/test。审计使用显式
划分文件 `configs/splits/demo_primary_data_dev_split_v1.json`
（`provenance = DEVELOPMENT_ONLY`，80/10/10，seed 42）：

| split | 可用 | 完整 | 不完整 |
|---|---:|---:|---:|
| train | 1455 | 1455 | 0 |
| val | 145 | 145 | 0 |
| test | 291 | 291 | 0 |

实测可用占比 `1455:145:291 ≈ 10:1:2`，与官方目标比例一致（audit 自动校验通过）。

> 该划分只用于流程开发与 smoke test，**不是正式实验划分**。

### 2.2 目录与文件组织（实测）

```text
primary_data/primary_data/
├── domain1/              1891 × blade_sample_<id>.dat
├── domain3/              1891
├── main_blade_down/      1891
├── main_blade_inlet/     1891
├── main_blade_outlet/    1891
├── main_blade_skin/      1891
└── main_blade_up/        1891
primary_data/lhs_samples_train.csv   1891 行 × 6 参数（行序 = case 编号顺序）
```

- 共 13,237 个 `.dat` 文件，合计 2.341 GB（平均值 176,857 B/文件）。
- 0 个 0 字节文件；0 个 `.pending.dat` / `.dat.slimtmp`。
- 实测每个算例约 **1.238 MB**；1891 例约 **2.18 GiB**。

### 2.3 `.dat` 格式（实测：8 列）

| 列 | 名称 | 单位（标注） | 抽样最小值 | 抽样最大值 |
|---|---|---|---:|---:|
| 0 | y | m | -0.0329940 | 0.0596235 |
| 1 | z | m | -0.0843000 | 0.1678800 |
| 2 | rho | kg/m³ | 0.544794 | 1.224755 |
| 3 | p | Pa | 43,443.18 | 101,333.47 |
| 4 | tke | m²/s² | 1.12e-05 | 1,578.114 |
| 5 | vy | m/s | -43.0360 | 310.3186 |
| 6 | vz | m/s | -91.7058 | 225.8023 |
| 7 | mut | Pa·s（标注） | 1.05e-14 | 0.0256168 |

- 无表头、空格分隔、科学计数法；行数严格等于 §2.4。
- `mach` **不在文件中**，由 `sqrt(vy²+vz²) / sqrt(1.4·p/rho)` 派生（与 demo 预处理
  脚本一致，gamma 可配置）。
- 抽样 45 例 × 7 zone × 9483 行 × 8 列 = 3,413,880 个数值，**0 NaN / 0 Inf**。

### 2.4 区域与固定点数（实测，全部 1891 例一致）

| zone | 规定行数 | 实测行数集合 | 文件数 | 坐标范围（y / z，抽样） |
|---|---:|---|---:|---|
| domain1 | 833 | {833} | 1891 | y[-0.00255, 0.05962] z[0.07000, 0.16788] |
| domain3 | 833 | {833} | 1891 | y[-0.03299, 0.02532] z[-0.08430, -0.01700] |
| main_blade_down | 2193 | {2193} | 1891 | y[-0.03299, 0.03169] z[-0.01700, 0.07000] |
| main_blade_inlet | 357 | {357} | 1891 | y[-0.00993, 0.00273] z[-0.01700, -0.00055] |
| main_blade_outlet | 357 | {357} | 1891 | y[0.01745, 0.04158] z[0.05132, 0.07000] |
| main_blade_skin | 2717 | {2717} | 1891 | y[-0.00311, 0.03598] z[-0.00306, 0.05750] |
| main_blade_up | 2193 | {2193} | 1891 | y[-0.00027, 0.05962] z[-0.01700, 0.07000] |
| **合计** | **9483** | — | 13,237 | — |

### 2.5 输入参数（demo：6 维，训练集实测范围）

| 参数 | 最小值 | 最大值 |
|---|---:|---:|
| Xthick | 0.150349 | 0.449892 |
| Tmax | 0.040012 | 0.069980 |
| Metal2 | 6.003047 | 23.998498 |
| Solidity | 1.000993 | 1.999678 |
| Incidence | -3.998508 | 3.994437 |
| Mach | 0.300261 | 0.699940 |

> CSV 的 `Mach` 是**设计工况标量**；`.dat` 中按列派生的 `mach` 是**逐点局部马赫数**，
> 两者不是同一个量，代码中分别记录，不混用。

### 2.6 行序与坐标（关键事实）

`blade_sample_1` 与 `blade_sample_1891` 的前 3 行 `(y, z)` **不相同**：
行号只在该文件内部稳定，跨算例不对应同一空间位置。因此训练侧：

- 不按行号 reshape 成图像；
- PCA/MLP 路线与 U-Net/FNO 路线统一走**训练侧目标网格**（见 §4）；
- 归一化统计只从训练集的网格单元/参数拟合。

### 2.7 内存与读取

- 单算例 7 个文件约 1.24 MB；全部 1891 例约 2.18 GiB。
- 读取实现：逐算例、逐 zone 流式解析，绝不一次性载入全量。
- 缓存：分片 HDF5（chunk = 1 个样本，lzf 压缩，可换成 `.npy` memmap），
  可增量复用；缓存不含原始坐标，因此**不能**替代原始数据做溯源。

---

## 3. 195k 真实数据规格（用户确认）

### 3.1 数据结构（真实数据）

```text
<root>/CFX_dat/{train,val,test}/{zone}/{case_id}.dat
<root>/{train,val,test}_operating_conditions.csv
zone 行数：833/833/2193/357/357/2717/2193
7 列：y z p rho v w mach（顺序固定，从未打乱）
case_id = G + 7 位数字（G0000001；每个 split 独立，均从 1 开始）
样本身份：(split, case_id)
划分：候选 150000/15000/30000；实际交付 100000/10000/20000 = 10:1:2
```

### 3.2 与 demo 的差异（代码已按真实规格适配）

| 项 | demo（已实测） | 真实新数据 | 代码处理 |
|---|---|---|---|
| 列数 | 8 | 7 | 真实配置固定 `file_schema: cfx7`；列数不符直接报错 |
| mach | 派生 | 原生存储 | `cfx7` 直接读取；`cfx8`（demo）用 gamma 派生 |
| case 文件名 | `blade_sample_<n>.dat` | `G0000001.dat` | `data.case_id.filename_template` |
| 目录 | `<root>/<zone>/` | `<root>/CFX_dat/<split>/<zone>/` | `data.layout: cfx` + `data.data_subdir` |
| 输入参数 | 6（行序映射） | 13（case_id 列映射） | `data.params.case_id_column` + `param_columns: auto` |
| 划分 | 无官方划分 | 三个 split 目录 + 三张 CSV | 直接使用目录/CSV；不自动切分；比例 10:1:2 |
| 目标场 | mach | mach（原生） | `data.output_fields: [mach]` |

> 仓库内 `dataset/operating_conditions/*.csv` 的表头为 **14 列**：
> `case_id, Xthick, Tmax, Metal2, Solidity, Metal1, T1, T2, Xmean, K_m, Ks1, Ks2, Incidence, Mach`
> → 输入维度 **13**（11 个几何参数 + Incidence + Mach）。

### 3.3 启动前自动预检（例行步骤，不需要额外材料）

以下项目由 `python -m training.cli audit` 在数据所在机器自动完成：

- 统计 `CFX_dat/{train,val,test}` 的数量并校验 10:1:2；
- 按固定 `cfx7` schema 校验 7 列、每 zone 行数（833/833/2193/357/357/2717/2193）；
- 校验 CSV 14 列、case_id 与 `.dat` 的对应关系；
- 统计缺 zone、0 字节文件、NaN/Inf；
- 报告 Incidence/Mach 的训练集覆盖（所有工况作为输入）。

---

## 4. 三种候选模型的可用性

```text
共同点
  所有路线都从同一份 sample manifest + snapshot 读取；
  输入参数与输出场均只做训练集拟合的归一化；
  test 不进入训练、早停、调参、checkpoint 选择。

PCA + MLP
  输入：13 维（新数据）/ 6 维（demo）参数（含 Incidence / Mach 工况）
  输出：固定网格上局部 Mach 场的展平向量 -> 训练集 PCA -> 系数 -> MLP
  P 只统计 MLP；K_PCA 单独记录。

U-Net / FNO
  输入通道：[mask, (gz, gy), 参数...]，输出局部 Mach 场（默认 1 通道）；
  mask=1 表示流体，叶片内部与无覆盖单元为 0；
  网格尺寸与 depth 必须匹配（U-Net 自动校验 H,W 可被 2^depth 整除）。

栅格化适配器（训练侧，版本 grid_v1）
  bbox 只用训练集拟合（防泄漏）；
  每个流体 zone 做线性插值（Delaunay）后按 cell 平均；
  叶片内部由 skin 点云围成的多边形判定为固体；
  每个样本的覆盖率写入缓存索引，`prepare` 会打印 mean/min。
```

**重要限制**：点云 → 网格是重采样，不是“恢复真实网格”。因此：

- 网格级指标与原始点级指标都会记录（`evaluation.point_level: true`）；
- 点级指标是把预测网格双线性采样回原始 `.dat` 节点，仍是近似值；
- 当前所有指标都是 `PROVISIONAL`，项目尚未冻结全局误差 `E`。

---

## 5. 数据读取与内存策略（已实现）

```text
读取      每个算例 7 个文件，np.asarray(text.split(), float64) -> (n, C)
校验      行数硬约束 / 列数 / 0 字节 / 非有限值（审计可放宽以统计而非中止）
缓存      按 snapshot 分片：fields(C,H,W) + mask(1,H,W) + params(D)
          HDF5 chunk=(1,C,H,W) + lzf；或 .npy memmap
内存      训练只按 batch 取数；PCA 拟合矩阵有 GiB 级上限保护
防泄漏    bbox / 归一化 / PCA 全部只用训练 split
```

---

## 6. 启动前自动预检（`audit` 自动完成，不需要人工提供材料）

1. **数量校验**：`CFX_dat/{train,val,test}` 各有多少个 `G\d{7}.dat`？
2. **7 列校验**：按固定 `cfx7` schema 检查列数；顺序约定 `y z p rho v w mach`。
3. **CSV 校验**：14 列（case_id + 13 参数）及 case 对应关系。
4. **目标网格**：运行参数，默认 96×288（z×y），可在 YAML 调整。
5. **输出场**：局部 `mach`（单通道），已确定；多场只改 `data.output_fields`。
6. **N 规则**：Scaling Law 的 N 按 case_id 排序后的前缀（当前实现），属研究协议。

---

## 7. 重新生成本报告

```bash
# 新数据（把 root 指向 CFX_dat 的父目录，并指定三个 CSV 的模板）
export COMPRESSOR_DATA_ROOT=/path/to/dataset
python -m training.cli audit --config configs/training/pca_mlp.yaml --sample-size 50 --write

# demo
python -m training.cli audit --config configs/training/demo_primary_data.yaml \
    --sample-size 15 --write
```

`audit` 只是只读检查；即使新数据的 schema/路径与预期不符，也会给出可操作的错误信息
（例如未知列数、CSV 缺列、split 文件缺失等），不会静默猜测。
