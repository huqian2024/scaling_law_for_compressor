# 训练代码开发状态（2026-11-30）

> 授权边界：用户已**明确授权训练代码开发**；**尚未授权**在任何 GPU HPC 上启动
> 正式训练、Slurm 作业或正式 Scaling Law 拟合。本文件记录代码交付状态，不改变
> 历史规划文档中的 `PROPOSED / PENDING` 决策。

---

## 1. 状态变化

```text
2026-10-28（历史）   GeomTurbo 195k 候选几何生产完成；CFD / 数据集 / 训练 NOT STARTED
2026-11-30（本次）   候选 195,000；HPC 实际交付 130,000 = 100,000 / 10,000 / 20,000（10:1:2）
                     用户确认：cfx7 列顺序固定为 y z p rho v w mach（不重排）
                     用户决策：训练:验证:测试 = 10:1:2（候选 195k；实际交付 130k）
                     用户决策：所有工况（Incidence/Mach）作为输入全部进入训练，不做工况留出
                     用户授权：开发完整训练系统（数据接口 + 三种模型 + 测试 + HPC 脚本）
                     用户决策：目标预测量 = 局部马赫数 mach（单通道）
                     用户决策：学习“几何 + 入口工况(Incidence, Mach) -> Mach 场”的映射，
                               不输入 case_id / sobol_index，不做按算例编号的直接对应
                     本次执行：代码、测试、数据审计、配置、HPC 启动脚本
                     本次未执行：正式训练、Slurm 提交、GPU 大规模占用、Scaling Law 拟合
```

历史文档（README / PROJECT_HANDOFF / TRAINING_TRANSITION_PLAN）中的
“训练未开始 / 数据未构建”等表述保留为历史记录；当前事实以本文件与
`docs/TRAINING_DATA_AUDIT.md` 为准。

### 1-A. 运行环境

```text
conda 环境：ai4s（scripts/*.sh 默认 CONDA_ENV=ai4s）
已验证：numpy 2.2.6 / torch 2.7.1+cu118 / CUDA available
本机 demo 训练与全部测试均在该环境执行
```

---

## 2. 交付物

```text
training/                       训练包（可 `python -m training.cli ...`）
├── cli.py                      audit / snapshot / prepare / train / evaluate / make-dev-split
├── config.py                   YAML + 默认值 + 环境变量展开 + 配置校验
├── data/
│   ├── schema.py               cfx8 / cfx7 两种文件 schema；field 单位与派生规则
│   ├── parser.py               只读 .dat 解析、行数硬约束、临时文件拒绝、case 发现
│   ├── manifest.py             参数 CSV 连接、split 归属、重复/跨 split 泄漏检查
│   ├── snapshot.py             内容哈希快照（只增不改）、前缀 N 选择规则
│   ├── validation.py           数据审计（结构全量 + 数值抽样）与 Markdown 渲染
│   └── dataset.py              PyTorch Dataset / DataLoader / 显式 index loader
├── preprocess/
│   ├── grid.py                 bbox（仅训练集）、分 zone 插值、叶片固体 mask、双线性采样
│   ├── cache.py                分片 HDF5（chunk=1 样本）或 .npy memmap，可复用
│   ├── normalize.py            训练集参数/场统计量，Normalizer
│   └── pca.py                  训练集 PCA、保存/加载、兼容性校验
├── models/
│   ├── pca_mlp.py              MLP + 冻结 PCA basis（P 不含 PCA）
│   ├── unet.py                 U-Net（mask + 坐标 + 参数条件通道）
│   └── fno.py                  自包含 2-D FNO（谱卷积，无外部依赖）
└── engine/
    ├── losses.py               masked MSE（field 权重可配）
    ├── metrics.py              MAE / RMSE / Relative L2 / 分场 / 分区 / 逐 case
    ├── trainer.py              AMP、早停、最优 checkpoint、Slurm 信号安全退出
    ├── evaluator.py            网格级与点级（原始 .dat 节点）评估
    ├── checkpoint.py           模型/优化器/调度器/AMP/步数/RNG/配置/快照/Git
    └── reproducibility.py      seed、device、环境与 Git 记录

configs/training/               example / pca_mlp / unet / fno / demo_primary_data
configs/splits/                 demo_primary_data_dev_split_v1.json（DEVELOPMENT_ONLY）
scripts/train_hpc.sh             环境激活 + 日志 + 调用 CLI（不指定分区/额度）
scripts/prepare_hpc.sh           快照 + 缓存 + 统计量 + PCA 的 HPC 预处理入口
tests/training/                  45 个测试（parser / manifest / snapshot / cache /
                                归一化 / PCA / 三模型 / 指标 / checkpoint /
                                CLI 端到端 / 真实 195k 契约回归）
docs/TRAINING_DATA_AUDIT.md      数据审计报告（195k 真实数据规格 + 1891 demo 实测）
docs/TRAINING_DATA_AUDIT.generated.md   demo 审计的自动渲染结果
docs/HPC_RUNBOOK.md              HPC 运行手册（目录 / hgpu-batch / 限额）
docs/如何登录服务器.pdf           组内 HPC 登录说明
docs/组内计算资源.pdf             组内 HPC 资源与 hgpu-* 用法
```

---

## 3. 已实现的关键约束

```text
数据只读       原始 .dat 不被修改；缓存是可重建的派生数据
真实划分       cfx 模式直接使用 {split}_operating_conditions.csv + split 目录；
               flat 模式必须提供显式 split 文件，拒绝静默随机切分
防泄漏         归一化 / PCA / 网格 bbox 只用训练 split
test 隔离      test 不进入 Trainer；只有训练结束后显式 --evaluate-test 才评估一次
快照           内容哈希 ID；已存在的快照文件永不被覆盖
P 定义         pca_mlp 的 P = MLP 参数；K_PCA 单独记录
续训标签       FROM_SCRATCH / CONTINUED_FROM_CHECKPOINT 写入每个 checkpoint 与 metrics
安全退出       SIGTERM / SIGUSR1 / SIGINT → 当前 step 后保存 last.pt 并退出
时间预算       training.max_wall_hours 在 epoch/step 边界优雅停止
断点续训       恢复模型/优化器/调度器/AMP/epoch/step/best/RNG，并校验快照一致
指标状态       全部 metrics 标记 PROVISIONAL；不定义官方 E
目标预测量     局部马赫数 mach（单通道）；configs/training/*.yaml 显式 output_fields: [mach]
学习对象       f(11D 几何 + Incidence + Mach; y,z) -> local Mach；不使用 case_id/sobol_index
数据契约       cfx7 列顺序固定 y z p rho v w mach（用户确认）；file_schema: cfx7
样本身份       (split, case_id)；三个 split 的 case_id 均从 G0000001 开始
划分           候选 195k；HPC 实际交付 130k = 100k/10k/20k（10:1:2）；snapshot/audit 校验
工况           所有 Incidence/Mach 作为输入进入训练，不做工况留出
缓存与原始数据 缓存只保存栅格化后的场/mask/参数（训练用派生视图）；
               原始 .dat（坐标、逐 zone 点云、行序）、manifest 与 zone 归属永久
               保留且只读；点级评估会重新读取原始 .dat，因此不丢失溯源信息
```

---

## 4. 验证证据（本地）

```text
完整测试（ai4s env, numpy 2.2.6, torch 2.7.1+cu118）
  conda run -n ai4s python -m pytest -q
  -> 248 passed, 17 subtests passed

base env（无 torch）:
  python -m pytest -q tests/training
  -> 26 passed, 3 skipped（torch 用例按 importorskip 跳过）
  注意：base 环境的 numpy 1.26 与历史工具 tools/geometry_final_decision_v1.py
  使用的 np.trapezoid（numpy>=2）不兼容，该 4 个历史测试在 base 下失败；
  与本轮训练代码无关，ai4s 环境全部通过。

demo 端到端（真实 1891 例数据，DEVELOPMENT_ONLY 10:1:2；conda ai4s）
  pca_mlp: 20/5/5, 1 epoch, K=20, P=138,516
           val rel-L2≈0.198, val RMSE≈0.0836（Mach 单位）, 点级 6 个 zone 已生成
  unet   : 1 epoch, val rel-L2≈0.281, test≈0.343
  fno    : 1 epoch, val rel-L2≈0.285, test≈0.348
  -> runs/demo_mach（pca_mlp + 点级）、runs/demo_mach_unet、runs/demo_mach_fno
     下 config.yaml / snapshot / model_info / history / metrics.json /
     best.pt / last.pt / preprocessing/ 全部生成
```

> 上述 demo 指标仅用于验证流水线（单通道 mach），**不是**任何模型质量或
> Scaling Law 结论；所有 metrics 均为 PROVISIONAL。

真实 195k 契约本地演练（**合成小样本，不是真实数据**；conda ai4s）

```text
目的    在数据所在机器执行 audit / prepare 之前，先验证真实数据契约的代码路径：
        layout=cfx + file_schema=cfx7（y z p rho v w mach）+
        case_id + 13 输入参数（11 几何 + Incidence + Mach）+ 官方 10:1:2
载体    tests/training/test_real_contract.py（3 项长期回归，fixture 在临时目录生成）
结果    audit     -> cfx7 识别、params_dim=13、splits 10/1/2、checks 全部 PASS
        prepare   -> 统计量只用 train 拟合（10 例）、params_dim=13、fields=[mach]
        train/eval-> model_info.params_dim=13、N=10、val 指标与 metrics_val.json 写出
边界    仅证明接口/契约可用，不代表任何真实数据或模型质量（metrics 仍 PROVISIONAL）；
        真实数据的 audit / prepare 仍必须在数据机器上各执行一次（见 §7-A）
```

---

## 5. 使用方式（HPC 目录 + YAML）

```text
目录布局（与组内 HPC 指南一致）
  ~/code/compressor_ai4s                本仓库
  ~/data/cfx_dataset                    CFX_dat/{train,val,test} + 三张 CSV
  ~/data/compressor_ai4s/snapshots      snapshot JSON（持久）
  ~/cache/compressor_ai4s               网格缓存（可重建）
  ~/logs/compressor_ai4s                runs/ + Slurm stdout/stderr
```

```bash
# 环境（conda 在用户目录：~/miniconda3 或 ~/conda；脚本会自动查找）
conda activate ai4s

# 0) 只读预检（submit-gateway 上直接跑或 hgpu）
python -m training.cli audit --config configs/training/pca_mlp.yaml --write

# 1) HPC 作业：预处理（快照 + 缓存 + 训练集统计量 + PCA）
cd ~/code/compressor_ai4s
hgpu-batch -g 1 -c 8 -m 32G -t 04:00:00 \
    -o ~/logs/compressor_ai4s/%x-%j.out -e ~/logs/compressor_ai4s/%x-%j.err \
    scripts/prepare_hpc.sh configs/training/pca_mlp.yaml

# 2) HPC 作业：训练（unet/fno 换 YAML 即可）
hgpu-batch -g 1 -c 8 -m 32G -t 08:00:00 \
    -o ~/logs/compressor_ai4s/%x-%j.out -e ~/logs/compressor_ai4s/%x-%j.err \
    scripts/train_hpc.sh configs/training/pca_mlp.yaml

# 3) 单独评估（checkpoint -> val / test）
python -m training.cli evaluate --config configs/training/pca_mlp.yaml \
    --checkpoint ~/logs/compressor_ai4s/runs/<run>/best.pt --split val

# 4) 本地 demo（1891 例，DEVELOPMENT_ONLY）
python -m training.cli train --config configs/training/demo_primary_data.yaml
```

HPC 限制（PDF）：单任务 ≤2 GPU、≤48 h（>12 h 自动 long QOS）、每用户 ≤2 active jobs。
详见 `docs/HPC_RUNBOOK.md`。

常用覆盖示例：

```bash
--set data.n_train=10000
--set model.pca_mlp.hidden_dim=1024 --set model.pca_mlp.num_layers=6
--set experiment.seed=43
--set training.batch_size=32
--set training.max_epochs=50
--set training.max_wall_hours=20
--set checkpoint.resume=runs/<run>/last.pt
```

---

## 6. 仍未决定（不在本轮擅自冻结）

1. 正式误差 `E` 的数学定义（场/单位/权重/mask/聚合/插值版本）；
2. 模型规模 `P` 网格与重复次数；
3. 训练阶梯最终档位（1k…100k 仍只是候选）；
4. 早停 patience / min_delta 的正式取值；
5. 目标网格分辨率（当前默认 96×288；输出场已定为 mach，不再列为待决）；
6. GPU 平台的分区、额度、单作业时限。

---

## 7. 下一步（需要用户指令）

```text
A. 在数据所在机器运行 audit + prepare（例行预检，自动完成，不需要额外材料）；
B. 确认目标网格与 N 阶梯等研究协议（输出场已定为 mach、工况全部作为输入）；
C. 用户显式授权后，在 HPC 上先跑 1k–5k 的流程验证训练（非正式 Scaling Law）。
```
