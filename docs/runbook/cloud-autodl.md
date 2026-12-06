# 云端后端参考：AutoDL（用完即弃，D102）

实例关机后物理卡会被释放，不再保留固定实例。模型在西北B区文件存储（`/root/autodl-fs/models`，开机自动挂载），环境在自定义镜像（`config/cloud.json` 的 `image`）。

## 启动与连接顺序
1. **无在线会话时不直接 `cloud up`**：请人在算力市场租西北B区机（CUDA ≥ 12.8；VLM 打标 ≥ 24GB，配音可用小卡；选 `config/cloud.json` 的 `image`），贴回 SSH 指令（`ssh -p 端口 root@主机`）与按量单价（元/小时）。
2. **连接与自检**：agent 提议 `cloud connect "<SSH原文>"`（弹卡写本地连接信息、生成 `data/cloud/ssh_config` 并软链模型目录），随后跑 `cloud doctor` 核对挂载/显存/模型/`[CODE]`（代码漂移先 `cloud sync-code`）。
3. **执行与结算**：`cloud up --rate <单价>` → `cloud push` → `cloud run tts --wait` → `cloud pull`；03.5 完或满足释放条件后提议 `cloud down`（已结算后补单价可再跑 `cloud down --rate <单价>` 改写最近一条估算账本）。
4. **环境变更**：远端装包或升级 torch 后须在控制台重新保存镜像并更新 `config/cloud.json` 的 `image`。
5. **系统盘改道（全季打标前）**：首次上传大体积打标帧前可提议 `cloud relocate-data`（弹卡、幂等）将远端 `data/` 迁至 `/root/autodl-tmp/data`；清旧帧用 `cloud clean-frames`。
