# 授权原片下载适配器

这个目录是 TikTok_Auto 的独立下载适配层。它不是去水印工具，也不会从 TikTok 页面寻找隐藏媒体地址、破解签名或绕过下载限制。

它只会下载创作者或权利人明确提供的原始 HTTPS 视频链接，并在落盘前验证真实分辨率。自动下载前必须同时满足：

- `source_type` 是 `creator_original`、`creator_authorized_url` 或 `tiktok_data_portability`。
- `rights_confirmed` 为 `true`。
- `watermark_attestation` 为 `creator_original_clean` 或 `owner_export_clean`。
- `authorization_reference` 为可审计的授权记录标识，不填 URL、Cookie 或密码。
- `source_url` 是 HTTPS，且其主机在 `config.yaml` 的 `authorized_originals_allowed_hosts` 白名单内。
- 实际视频至少为 1080×1920（横屏等价 1920×1080）。

## 填写来源表

在 `authorized_sources.csv` 中按视频 ID 填一行。不要在表中放密码、Cookie 或 API 密钥；带临时签名的链接也不会被写入运行输出。

```csv
video_id,source_url,source_type,rights_confirmed,watermark_attestation,source_label,authorization_reference
1234567890123456789,https://media.example.com/original/1234567890123456789.mp4,creator_original,true,creator_original_clean,Creator-provided master file,creator-permission-record-001
```

然后把 `media.example.com` 填进 `config.yaml` 的 `authorized_originals_allowed_hosts`。同一个 `video_id` 只能有一行。缺少合格来源时，自动化会输出 `authorized_original_unavailable`，不会下载低清或来源未知的文件。

## 合规来源

- 创作者或权利人提供的原始文件直链。
- 已获授权的 TikTok Data Portability 导出链接，仅限内容所有者授权范围。

TikTok 的 Display API 用于展示授权用户的视频元数据和嵌入，并不是通用媒体下载接口；Data Portability 是内容所有者授权导出路径。参见 [Display API](https://developers.tiktok.com/docs/en/display-api-overview) 和 [Data Portability](https://developers.tiktok.com/docs/en/data-portability-api-get-started)。
