# 采集模块

这个目录包含完整的采集源代码：读取 Excel 或腾讯文档里的关键词、国家和商品图；分页搜索 TikTok；用真实达人精灵页面数据核验点赞、播放和比率；核对商品、下载、分析素材；按国家保存归档，并把通过全部门槛的素材登记到工作台。模块使用自己的配置、日志和断点，不启动或调用旧项目的 Python 程序。

## 本地设置

1. 在本目录把 `config.example.yaml` 复制为 `config.yaml`。模板保留当前的筛选阈值和下载策略，但清除了实际文档和视觉服务地址。若用腾讯文档，填可访问的文档 URL；若用 Excel，把 `keyword_source` 设为 `local_xlsx` 并配置 `excel_path`。
2. 使用 Python 3.10+、Google Chrome、FFmpeg 与 FFprobe。Python 代码仅用标准库。采集通过本机 Chrome DevTools 与页面交互，不启动 Playwright。默认使用本目录私有 `chrome-profile`；使用受信任的专用 Chrome Profile，先自行完成登录并安装/登录达人精灵。可指定 `profile_path`、本机 `chrome_executable` 和专用 `cdp_endpoint`（模板使用 9322），避免连到其它会话。登录或验证码需要人工在保留的页面完成。
3. 在本机配置视觉服务地址、模型和两个授权的 API 槽位；凭据填入忽略提交的 `.env`（格式见 `.env.example`）。实际请求可能计费。授权原片模式的配置和示例在 [authorized_source_downloader](authorized_source_downloader/README.md)；VidBee 下载仍以本机 Automation API 为外部依赖。只有内容、文件哈希、参考图、原片授权及无水印凭据均符合规则的条目才能进入工作台。
4. 新部署默认不带浏览器登录态、私人文件、旧任务或缓存。启动前先检查这里的本地配置，勿将其提交到仓库。Chrome 扩展由其发布方安装，不在源代码包中再分发。

## 运行与恢复

```sh
python3 run.py --first-eligible       # 核验并写入首条可用素材后停止
python3 run.py                        # 跑完一轮
python3 run.py --watch 1800            # 每轮成功后等待 30 分钟再采集
python3 run.py --archive-only         # 整理已下载记录，不新搜索或下载
python3 run.py --rescreen-downloaded --video-id <id> --context-id <context>
```

操作中按 Ctrl+C，程序在当前步骤结束后保存断点并退出。相同工作区有排它锁；恢复时复用保存的候选、下载回执及内容分析，结果未知的内容请求不会自动重发。只在你明确允许再次调用时才使用 `--retry-semantic`。相对路径都以本目录为基准；工作台应读取同一配置的下载目录与 `output/videofusion_inbox.json`。常规结果在 `output/{candidates,accepted,manual_review,rejected}.csv`，详细日志在 `logs/run.log`。

离线测试：在本目录运行 `python3 -B -m unittest discover -s tests`。合成媒体测试要求 FFmpeg/FFprobe；前端取样回归要求 Node.js。实际采集和付费服务不属于离线测试。
