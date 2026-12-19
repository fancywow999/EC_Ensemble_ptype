# EC_Ensemble_ptype

面向 GitHub Actions 云端自动运行的 **湖南省全县级（14 个地级市/州、123 个县市区）ECMWF IFS 集合预报降水类型（`ptype`）概率时序图** 生成与坚果云 WebDAV 自动上传系统。

## 功能特性

- **全省县级全覆盖**：内置 [data/hunan_stations.json](data/hunan_stations.json)，涵盖湖南省 14 个市州全部 122 个县级行政区及怀化市洪江区（共 123 个县级站点坐标）。
- **ECMWF Open Data 多源容错**：基于 `ecmwf-opendata` 拉取 0.25° IFS 集合预报（50 扰动成员 `enfo/pf` + 1 控制成员 `oper/fc`，共 51 成员；默认 `full` 模式取满 **53 个时次**：0–72h 每 3h + 78–240h 每 6h），默认优先 `azure`（GitHub Actions 运行在 Azure 机房内，避免 AWS S3 全局 503 SlowDown 及 EC 官方 500 连接限流），失败或超时在 ~10 秒内快速全局降级并依次切换 `ecmwf` → `google` → `aws`。
- **流式解码与低磁盘占用**：逐时效下载并用 `eccodes` 在内存中提取湖南站点格点值后立即删除临时 GRIB2 文件，云端磁盘峰值 < 300 MB。
- **高清与体积兼顾**：采用气象相态过渡配色与粗体县名排版，除全部 123 张县级单站图外，还为 14 个市州各生成一张 150 DPI 总览图（怀化总览图自动排除同格点的中方县以 4×3 满排）；通过 Pillow 自适应索引量化 + 最高级 PNG 压缩，单站图仅 **~41 KB**、地市总览图仅 **~80–160 KB**，全省合计仅 ~7 MB。
- **坚果云 WebDAV 自动归档**：严格从环境变量 / GitHub Secrets 读取凭证，按 `{起报时间}/{地级市名}/{县市区名}_{起报时间}起报.png` 自动 `MKCOL` 建目录（自动忽略 `405`）、UTF-8 编码中文路径并带重试与限流间隔 `PUT` 上传。
- **精准外部触发**：GitHub Actions 仅开启 `workflow_dispatch`，搭配 `cron-job.org` 在每天 **03:55、15:55（北京时间）** 精准触发，确保 Azure 镜像已同步完整后高速拉取。

## 输出目录结构

```text
2026120920/
├── 长沙市/
│   ├── 芙蓉区_2026120920起报.png
│   └── ...
├── 怀化市/
│   ├── 芷江县_2026120920起报.png
│   └── ...
└── ...（共 14 个市州）
```

## GitHub Secrets 配置

在仓库页面进入 **Settings → Secrets and variables → Actions → New repository secret**，添加以下 Secrets：

| Secret 名称 | 必填 | 说明 |
|---|---|---|
| `WEBDAV_USER` | 是 | 坚果云登录邮箱 |
| `WEBDAV_PASS` | 是 | 坚果云第三方应用密码（非登录密码，在坚果云网页端「账户信息 → 安全选项 → 第三方应用管理」中生成） |
| `WEBDAV_URL` | 否 | 坚果云基础 WebDAV 路径，默认 `https://dav.jianguoyun.com/dav/EC_Ensemble/Plots/` |

## 本地运行与调试

```bash
# 安装依赖（macOS/Linux 需先安装 ecCodes 系统库）
pip install -r requirements.txt

# 本地调试（仅绘制怀化市并跳过坚果云上传）
python main.py --cities 怀化市 --skip-upload

# 手动指定 UTC 起报时次（例如 2026120912 对应 2026120920 BJT）
python main.py --init-utc 2026120912 --skip-upload
```

## 免责与安全声明

本仓库为公开仓库，代码内不包含任何账号、密码或 Token；所有凭证均通过环境变量或 GitHub Secrets 注入。气象数据来源为 ECMWF Open Data（CC-BY-4.0）。
