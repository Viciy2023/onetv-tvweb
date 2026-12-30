# onetv-tvweb

壹家电视（ONETV）地方台 `tv-web` 纯数据规则包的公开源仓库与自动编译发布流水线。

## 来源与许可证

本仓库 `upstream-tv-web/` 目录镜像自开源项目 [VonChange/utao（油桃TV / 土拨鼠浏览器）](https://github.com/VonChange/utao) 的 `web/tv-web` 前端源码与地方台数据（**GPL-3.0**），许可证原文见根目录 [`LICENSE`](LICENSE)；上游版权归原作者所有。

`overlay/`、`scripts/` 与 GitHub Actions 流水线为本项目维护，同样以 GPL-3.0 发布。

## 工作方式

- GitHub Actions 定时（每 6 小时）+ 手动检查上游仓库 `web/tv-web` 变动；
- 上游有更新时，拉取 `upstream-tv-web/` 后与 `overlay/`（自有 `url_mapping.json`、分组/频道增删改）合并；
- `scripts/pipeline.py` 复刻上游 `huo.js` 规则并编译 `tv2.yml` → 紧凑 `tv2.json`，再按 App 端 `TvWebValidator` 同款规则校验（频道总数/央视组/卫视组不得低于种子 50%、无空台名、非法 URL 比例 ≤5%）；校验不通过直接失败，不发布、不覆盖线上；
- 校验通过且数据指纹发生变化时，自增本仓库自己的单调版本号 `ourVersion`（与上游版本号解耦），只打包 3 个纯数据 JSON：`update.json`、`js/cctv/tv2.json`、`config/url_mapping.json` 为 `tv-web-v<N>.zip`；
- 先上传版本化 zip 到 Cloudflare R2，再更新 `tv-web/update.json` 清单，并回读校验后把 `state.json` 提交回本仓库（带 `[skip ci]` 防止循环触发）；
- App 客户端只读取 R2 上的 `https://oneiptvapk.alibabagroup.de5.net/tv-web/update.json`，绝不直连上游。

> 安全边界：热更新只允许上述 3 个纯数据 JSON；解析脚本（`detail.js` / `common.js` / `tv.user.js`）永不热更，只随 App 的 APK 发布。

## 本地运行

```bash
pip install pyyaml
python scripts/pipeline.py            # 仅编译校验与本地产物（不联网）
# 上传 R2 需要环境变量 R2_ACCOUNT_ID / R2_API_TOKEN / R2_BUCKET
python scripts/pipeline.py --upload
```

GitHub Actions 需要在仓库 Secrets 配置：`R2_ACCOUNT_ID`、`R2_API_TOKEN`、`R2_BUCKET`。
