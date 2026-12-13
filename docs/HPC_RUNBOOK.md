# HPC 运行手册（组内 Slurm 集群）

> 依据：`docs/如何登录服务器.pdf`、`docs/组内计算资源.pdf`（2026-12-13 新增）。
> 本文只描述如何在本仓库使用该集群；不重复 PDF 的登录/VPN 步骤。

---

## 1. 目录布局（与 PDF 推荐一致）

```text
~/code/compressor_ai4s             本仓库（git clone 到这里）
~/data/cfx_dataset                 原始 CFX 数据（软链到 ~/data/CFX_dat）：
                                     CFX_dat/{train,val,test}/{zone}/G0000001.dat
                                     {train,val,test}_operating_conditions.csv
                                     实际交付 100000 / 10000 / 20000（10:1:2）
                                     候选参数全表在 ~/data/operating_conditions_candidates
~/data/compressor_ai4s/snapshots   版本化 snapshot JSON（持久，勿删）
~/cache/compressor_ai4s            网格缓存（可重建；可随时清理）
~/logs/compressor_ai4s             runs/（history、metrics、checkpoints）+ Slurm 输出
~/images                           自定义容器镜像（本仓库不用）
```

默认配置已按此布局写入 `configs/training/*.yaml`（真实数据）：

```yaml
data:
  root:         ${COMPRESSOR_DATA_ROOT:-~/data/cfx_dataset}
  cache_dir:    ${COMPRESSOR_CACHE_DIR:-~/cache/compressor_ai4s}
  snapshot_dir: ${COMPRESSOR_SNAPSHOT_DIR:-~/data/compressor_ai4s/snapshots}
run:
  dir:          ${COMPRESSOR_RUN_DIR:-~/logs/compressor_ai4s/runs}
```

如实际路径不同，只需 export 对应变量，不改代码。

> `configs/training/demo_primary_data.yaml` 是本地 1891 例 demo，仍使用仓库内
> `dataset/` 与 `runs/`（gitignored），不属于 HPC 生产布局。

---

## 2. 环境（conda ai4s）

PDF 说明容器默认没有 conda；把 Miniconda/Miniforge 安装在自己目录
（`~/miniconda3` 或 `~/conda`），并创建 `ai4s` 环境：

```bash
# 在 hgpu-shell 中执行一次
conda create -n ai4s python=3.10
conda activate ai4s
# 按 environment/ai4s_packages.txt 安装（torch / numpy / scipy / sklearn / h5py 等）
```

`scripts/train_hpc.sh` / `scripts/prepare_hpc.sh` 会自动尝试
`~/miniconda3`、`~/conda`、`~/anaconda3` 下的 `conda.sh`，再 `conda activate ai4s`；
也可用 `CONDA_ENV=其他环境名` 覆盖。

---

## 3. 提交方式（submit-gateway + hgpu-batch）

只登录 `submit-gateway`，GPU 通过 Slurm 获得。

```bash
# 0) 登录后更新代码
cd ~/code/compressor_ai4s
git pull

# 1) 预检（建议先在 hgpu-shell 或 hgpu 中跑，几分钟）
hgpu -g 1 -c 4 -m 16G -t 00:30:00 \
    python -m training.cli audit --config configs/training/pca_mlp.yaml --write

# 2) 预处理（快照 + 网格缓存 + 统计量 + PCA）
mkdir -p ~/logs/compressor_ai4s
hgpu-batch -g 1 -c 8 -m 32G -t 04:00:00 \
    -o ~/logs/compressor_ai4s/%x-%j.out \
    -e ~/logs/compressor_ai4s/%x-%j.err \
    scripts/prepare_hpc.sh configs/training/pca_mlp.yaml

# 3) 训练（注意：日志/产出目录已在配置中指向 ~/logs 与 ~/cache）
hgpu-batch -g 1 -c 8 -m 32G -t 08:00:00 \
    -o ~/logs/compressor_ai4s/%x-%j.out \
    -e ~/logs/compressor_ai4s/%x-%j.err \
    scripts/train_hpc.sh configs/training/pca_mlp.yaml

# U-Net / FNO 只需换配置
hgpu-batch -g 1 -c 8 -m 32G -t 08:00:00 \
    -o ~/logs/compressor_ai4s/%x-%j.out \
    -e ~/logs/compressor_ai4s/%x-%j.err \
    scripts/train_hpc.sh configs/training/unet.yaml
```

不写脚本也可直接 wrap：

```bash
hgpu-batch -g 1 -c 8 -m 32G -t 08:00:00 \
    --wrap 'cd ~/code/compressor_ai4s && scripts/train_hpc.sh configs/training/pca_mlp.yaml'
```

---

## 4. 资源与队列限制（来自 PDF）

```text
单任务 GPU 上限        2
单任务时长上限         48 h（默认 1 h；>12 h 自动进入低优先级 long QOS）
每用户 active jobs     2（运行 + 排队）
submit-gateway         无 GPU、无 Docker、无 sudo；只做编辑/提交/看日志
```

建议：

- 先用 `-t 04:00:00` 跑通 `audit/prepare`，再按实际 epoch 时间申请训练时长；
- 训练配置中 `training.max_wall_hours` 设成略小于 Slurm 时限（例如 7.5 h），
  配合 `checkpoint.resume` 可以在被时间上限中断后继续；
- 超过 12 h 会自动降优先级，尽量拆分或用续训。

---

## 5. 常用命令

```bash
squeue -u $USER
scontrol show job JOBID
scancel JOBID
sacct -j JOBID --format=JobID,JobName,State,Elapsed,Timelimit,AllocTRES
```

---

## 6. 产物位置

```text
~/logs/compressor_ai4s/runs/<run>/        config.yaml / metrics.json / history /
                                          best.pt / last.pt / preprocessing/
~/logs/compressor_ai4s/*.out / *.err      Slurm stdout/stderr
~/data/compressor_ai4s/snapshots/         snapshot JSON（只增不改）
~/cache/compressor_ai4s/                  分片网格缓存（可删除重建）
```
