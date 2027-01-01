# AyaHub

AyaHub 是 ModelLocker 的独立中文入口。它复用上游的 GGUF 文件头、ModelScope、断点续传和校验逻辑。运行时无需 GPU，不启动推理服务，不导入上游数据库。

## 安装

使用 Linux、Docker Compose、用户级 systemd、OpenSSL 和已有的 AyaCI Dagu 实例。确保当前用户可以使用 Docker，Dagu 调度器与当前用户共享 Docker 环境。先设置 LAN_IP、MODEL_DIR 和 CI_DIR，分别指向内网地址、已有模型的绝对目录和含 bin/dagu 与 dagu/dags 的 AyaCI 绝对目录。部署路径避免空格。

```sh
docker build -f Dockerfile.ayahub -t ayahub:local .
mkdir -p "$HOME/dockers/ayahub"
cp deploy/ayahub/{bridge.py,compose.yaml,install.sh} "$HOME/dockers/ayahub/"
cd "$HOME/dockers/ayahub"
LAN_IP="$LAN_IP" MODEL_DIR="$MODEL_DIR" CI_DIR="$CI_DIR" bash install.sh
```

浏览器访问内网地址的 8770 端口，账号为 ayahub。首次安装生成 data/password，保存在服务端。替换为至少 16 字节的随机 ASCII 密码后重启 web 生效。HTTP Basic 会在网络上传输可还原的凭据，只能在可信内网使用。不要对公网开放。数据目录含凭据、记录与任务，备份时注意保密。升级前暂停下载，重建镜像并重新运行安装脚本，保留 data 和 sent。用户级定时器需在注销后继续工作时请启用 lingering。

## 使用

- 重新扫描仅读取原目录，跳过隐藏项、符号链接与专用 AyaHub 子目录。支持标准五位编号的分片，检查 GGUF 分片声明、Safetensors 偏移及同名索引。缺配置或词表时会提示。打包量化的存储元素数可能与逻辑参数量不同。文件头扫描不能证明权重可用。
- 点击模型名查看张量分布。同一顶层目录下的视觉、MTP、DFlash 和草稿文件自动列为候选，可手动保存选择。挂载提示覆盖运行中和已停止的 Docker 容器，目录挂载可能覆盖多个模型，无法证明 GPU 已加载。原目录只读。
- 在模型详情点击“删除模型快照”，核对列表后确认。一次下载的所有权重、辅助文件、配置和词表会一起永久删除，相关测试记录和关联也会清除。其他下载快照和任务历史保留。请先解除相关容器挂载并等待挂载信息刷新。后台任务执行中、挂载信息超过 90 秒未更新或快照含清单外文件时无法删除。
- 显存估算按主权重与所选辅助权重的文件大小，加单请求全注意力 FP16 KV，再预留 10%。KV 字节数为层数 × KV 头数 × 头维度 × 上下文 × 4。缺参数时仅估算权重。兼容性和吞吐量由用户按引擎版本、拓扑和测试条件手工登记。
- 添加模型时输入公开仓库名，选择文件。Safetensors 建议选择完整分片、索引、配置和 tokenizer。每次选择会生成独立快照，分次提交不会合并。只列出有可核对摘要且格式受支持的文件，忽略远程程序。提交时重新确认修订，下载到 AyaHub/.partial，验证权重 SHA256 和其他文件的 SHA256 或 Git blob 后发布至 AyaHub 子目录。暂停在下载检查点或文件之间生效，恢复时沿用已有部分。重复检测需先执行 SHA256 任务，会读取全部选中权重。
- 服务通过共享任务目录每 15 秒向 Dagu 提交固定工作流，仅传入任务 ID。Dagu 运行 docker exec，网页容器不挂载 Docker Socket。任务按锁串行执行。在任务中心按 ID 对照 Dagu 日志。若调度异常，检查 systemctl --user status ayahub-dispatch.timer、journalctl --user -u ayahub-dispatch.service 和 docker compose logs。中断任务可在工作进程退出后恢复。
