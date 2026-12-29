# Flow2API

<div align="center">

[![License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.8%2B-blue.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/fastapi-0.119.0-green.svg)](https://fastapi.tiangolo.com/)
[![Docker](https://img.shields.io/badge/docker-supported-blue.svg)](https://www.docker.com/)

**一个功能完整的 OpenAI 兼容 API 服务，为 Flow 提供统一的接口**

**简体中文** | [English](README_EN.md)

</div>

## ❤️赞助商

<table>
<tr>
<td width="180" align="center" valign="middle">
  <a href="https://useapi.net/docs/articles/google-flow-api-zh?utm_source=flow2api&utm_medium=referral&utm_campaign=flow2api-sponsor">
    <img src="https://useapi.net/assets/images/sponsor/useapi-banner.png" alt="useapi.net" width="150">
  </a>
</td>
<td valign="middle">
  感谢 <strong>useapi.net</strong> 赞助了本项目！<strong>一个订阅，全部最新模型</strong>：用你自己的账号，通过 API 调用，无需自己部署，每月固定 $15。<br>
  <strong>视频</strong>：Seedance 2.6（30 秒，最高 4K）、Kling 4.5 Preview（45 秒）、PixVerse V7（长达 1 分钟）、HappyWan Prime（4K HDR）、Omni 1.2 Flash、Veo 3.1，还能替换自己视频里的人物或产品<br>
  <strong>图片</strong>：Nano Banana 3、GPT Image 2.6、Kling Image 4.0（8K）、Midjourney v8.2，还能把一张照片变成可编辑的海报<br>
  <strong>音乐和配音</strong>：Lyria 4、Mureka V9.5、MiniMax Music 3.0、ElevenLabs v4<br>
  <strong>Google Vids</strong>：免费 Google 账号可用，<strong>无需验证码</strong>，额度与 Flow 分开<br>
  <a href="https://useapi.net/docs/articles/google-vids-api-zh?utm_source=flow2api&utm_medium=referral&utm_campaign=flow2api-sponsor">Vids 中文教程</a> · <a href="https://useapi.net/docs/articles/google-flow-api-zh?utm_source=flow2api&utm_medium=referral&utm_campaign=flow2api-sponsor">Flow 中文教程</a> · <a href="https://useapi.net/docs/articles/swap-person-or-product-in-video-api-zh?utm_source=flow2api&utm_medium=referral&utm_campaign=flow2api-sponsor">视频换人、换产品</a> · <a href="https://useapi.net/models?utm_source=flow2api&utm_medium=referral&utm_campaign=flow2api-sponsor">全部模型</a> · <a href="https://buy.stripe.com/8x2aEX4Bd8Vh9PMg4qeUU03?client_reference_id=flow2api">订阅</a><br><br>
  Thanks to <strong>useapi.net</strong> for sponsoring this project! <strong>One subscription, all the newest models</strong>: an API on your own accounts, nothing to self-host, a flat $15/month.<br>
  <strong>Video</strong>: Seedance 2.6 (30 seconds, up to 4K), Kling 4.5 Preview (45 seconds), PixVerse V7 (up to a full minute), HappyWan Prime (4K HDR), Omni 1.2 Flash and Veo 3.1. Or swap the person or product in a video you filmed<br>
  <strong>Images</strong>: Nano Banana 3, GPT Image 2.6, Kling Image 4.0 (8K), Midjourney v8.2. Or turn one photo into a poster you can edit<br>
  <strong>Music and voices</strong>: Lyria 4, Mureka V9.5, MiniMax Music 3.0, ElevenLabs v4<br>
  <strong>Google Vids</strong>: works on a free Google account, <strong>no captcha</strong>, an allowance separate from Flow<br>
  <a href="https://useapi.net/docs/api-google-vids-v1?utm_source=flow2api&utm_medium=referral&utm_campaign=flow2api-sponsor">Vids docs</a> · <a href="https://useapi.net/docs/api-google-flow-v1?utm_source=flow2api&utm_medium=referral&utm_campaign=flow2api-sponsor">Flow docs</a> · <a href="https://useapi.net/docs/articles/swap-person-or-product-in-video-api?utm_source=flow2api&utm_medium=referral&utm_campaign=flow2api-sponsor">Swap a person or product</a> · <a href="https://useapi.net/models?utm_source=flow2api&utm_medium=referral&utm_campaign=flow2api-sponsor">All models</a> · <a href="https://buy.stripe.com/8x2aEX4Bd8Vh9PMg4qeUU03?client_reference_id=flow2api">Subscribe</a>
</td>
</tr>
<tr>
<td width="180" align="center" valign="middle">
  <a href="https://www.ipwo.net/?ref=githubflow2api">
    <img src="static/sponsors/ipwo-logo.png" alt="IPWO" width="150">
  </a>
</td>
<td valign="middle">
  感谢 <a href="https://www.ipwo.net/?ref=githubflow2api"><strong>IPWO</strong></a> 赞助本项目，为 AI 应用与自动化工作流提供稳定的网络连接支持。IPWO 提供全球住宅代理 IP 服务，拥有超过 9,000 万个住宅 IP，覆盖 195+ 个国家和地区，支持 HTTP(S) 和 SOCKS5。动态住宅代理可免费测试，静态住宅代理低至 <strong>9.9 元/月/条</strong>。优惠码：<code>0204</code>。<br>官网：<a href="https://www.ipwo.net/?ref=githubflow2api">www.ipwo.net</a><br><br>
  Thanks to <a href="https://www.ipwo.net/?ref=githubflow2api"><strong>IPWO</strong></a> for sponsoring this project and providing reliable connectivity for AI applications and automated workflows. IPWO offers over 90 million residential IPs across 195+ countries and regions, with support for HTTP(S) and SOCKS5. Rotating residential proxies are available for a free trial. Static residential proxies start at <strong>¥9.90 per IP per month</strong>. Promo code: <code>0204</code>.<br>Website: <a href="https://www.ipwo.net/?ref=githubflow2api">www.ipwo.net</a>
</td>
</tr>
</table>

## ✨ 核心特性

- 🎨 **全规格图像生成** - 支持全部 **14 种宽高比** 与 **1K / 原生 2K（Nano Banana 3，失败或 Free 自动回退 `SPrCad`） / 4K / 8K（`LcEY2c` 异步放大）**，支持多轮连续对话生图/改图
- 🧠 **Thinking 与交互式局部编辑** - 支持 Nano Banana 3 Thinking 变体（`BELUGA_THINKING_MED` + thinking 枚举）、`thinkingConfig.thinkingLevel` 与 6 类 `SegmentEdit`（`prompt` / `remove` / `isolate` / `preserve` / `color` / `move`）
- 🧩 **Flow 高级图像工具** - 支持对象分割（`CsdYNb`）、图像拆图层（`b7qELb`）及分层 SVG 生成/读取（`NY6MHc` / `IeYTke`）
- 🎬 **视频生成与原生续写** - Veo 3.1 Lite 支持文生视频、图生视频、首尾帧和多图参考。Omni 1.2 Flash 支持 3–15 秒文生或图生视频，以及 3–10 秒原生音画续写。续写自动关联源视频的账号和 `project_id`。
- 🔌 **双协议对外兼容** - 主推官方 **Gemini `generateContent` / `streamGenerateContent`** 标准格式（含 `responseMimeType: "image/svg+xml"`），同时兼容 **OpenAI `/v1/chat/completions`** 与 `/v1/flow/images/*` REST 接口
- 🔄 **协议级账号与 Cookie 维护** - 定时刷新并校验完整 Google/Flow Cookie（支持 `hostOnly` 与双端域作用域、`browser/personal` 兜底），支持 `Free / Plus / Ult / Ultra (TIER1P5)` 分级调度、VideoFX Credits 实时查询与负载均衡
- 📱 **双语管理台 & 运维监控** - 内置简体中文 / English Web 管理后台（默认 `admin/admin`）、模型测试页 `/test`、代理支持、`/health` 健康检查与 `/metrics` Prometheus 指标

## 🚀 快速开始

### 验证码准备

- **第三方打码**（推荐搭配标准镜像）：[YesCaptcha](https://yescaptcha.com/i/13Xd8K)（支持 `RecaptchaV3TaskProxyless` / `M1` / `M1S7` / `M1S9`，默认推荐 `M1S9`）、[CapSolver](https://dashboard.capsolver.com/passport/register?inviteCode=z95yVf1HvixI)、[Captcha.run](https://captcha.run/sso?inviter=36179602-dbd1-4227-8ec8-98f8c0170c59)、[2Captcha](https://2captcha.com/auth/register/?from=24953866)
- **浏览器打码**：设置 `browser` / `personal` 模式即可本地过验证；Cookie 同步扩展：[Flow2API-Token-Updater](https://github.com/TheSmallHanCat/Flow2API-Token-Updater)

> **Cookie 导出注意（DBSC 约 2 小时失效问题）**：若登录会话启用了 Google **DBSC（Device Bound Sessions，设备绑定会话）**（常见于新版桌面 Chrome），导出的 Cookie 会包含 `__Secure-1PSIDRTS` / `__Secure-3PSIDRTS`；此类会话即使开启定时刷新，`accounts.google.com/RotateCookies` 也无法轮换 `__Secure-1PSIDTS` / `__Secure-3PSIDTS`，约 **2 小时**后会失效。导出时请确认 Cookie 中不含 `__Secure-1PSIDRTS` / `__Secure-3PSIDRTS` 并留意服务端日志中的 DBSC 告警；若触发 DBSC，建议改用未触发 DBSC 绑定的浏览器会话重新登录并导出（例如 Linux Chromium 或 `docker-compose.headed.yml` 容器内有头浏览器通常不会触发桌面 Chrome 的 DBSC 绑定）。

### 方式一：Docker 部署（推荐）

```bash
git clone https://github.com/TheSmallHanCat/flow2api.git
cd flow2api

# 标准模式（搭配第三方打码）
docker-compose up -d

# WARP 代理模式
docker-compose -f docker-compose.proxy.yml up -d

# 容器内有头打码模式（browser / personal，自带 Xvfb + Fluxbox，支持 INSTALL_PLAYWRIGHT_BROWSERS=true|false）
docker compose -f docker-compose.headed.yml up -d --build
```

> 默认挂载 `./tmp:/app/tmp`；缓存超时设为 `0` 表示“不自动过期删除”。有头模式下可通过 `PERSONAL_BROWSER_HEADLESS=true` 临时切回无头。

### 方式二：本地 Python 部署

```bash
git clone https://github.com/TheSmallHanCat/flow2api.git
cd flow2api
python -m venv venv && source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements.txt
python main.py
```

- 管理后台：**http://localhost:8000**（默认账号密码 `admin` / `admin`，登录后请立即修改）
- 模型测试页：**http://localhost:8000/test** | 健康检查：`GET /health` | Prometheus：`GET /metrics` | Token 状态：`GET /api/tokens`
- 界面支持右上角 **简体中文 / English** 无刷新切换，管理 API 支持 `Accept-Language: zh-CN | en`（词典位于 `static/locales/` 与 `extension/locales.json`）。

## 📋 支持的模型

### 图片生成与图像工具

当前对外暴露以下图片与图像工具模型（支持 **14 种宽高比** × **`{默认 1K, -2k, -4k, -8k}`**）；旧 `gemini-3.0-pro-image-*` 保留隐藏兼容，已下线的 Imagen 已移除。

| 模型族 / 别名 | 上游映射 | 能力与分级要求 |
|---|---|---|
| `gemini-3.1-flash-image-{ratio}[-2k\|-4k\|-8k]`<br>别名：`gemini-3.1-flash-image` / `nano-banana-2.1` | `BELUGA` | Nano Banana 2.1（1K/2K: Free；4K: Pro；8K: Ultra `TIER1P5`） |
| `gemini-3.1-flash-lite-image-{ratio}[-2k\|-4k\|-8k]`<br>别名：`gemini-3.1-flash-lite-image` / `nano-banana-2-lite` | `HARBOR_SEAL` | Nano Banana 2 Lite（分级同上） |
| `gemini-3.1-flash-image-thinking-{low,medium,high}-{ratio}[-2k\|-4k\|-8k]`<br>别名：`nano-banana-3`（默认 `thinking-medium`，可按 `thinkingLevel` 切换档位） | `BELUGA_THINKING_MED` + thinking 枚举 | Nano Banana 3 Thinking 思考档位变体（分级同上；Plus+ 支持原生 2K） |
| `gemini-3.0-pro-image-{ratio}[-2k\|-4k\|-8k]`（隐藏）/ 别名 `nano-banana-pro` | `GEM_PIX_2` | Nano Banana Pro 旧名兼容 |
| `gemini-flow-svg`（或传 `responseMimeType: "image/svg+xml"`） | `NY6MHc` | 分层 SVG 生成（需 Plus `PAYGATE_TIER_ONE`+） |
| `gemini-flow-layers` / `gemini-flow-segments` | `b7qELb` / `CsdYNb` | 图像拆图层（Plus+）/ 对象分割（Free+） |

- **14 种宽高比**：`1:1` (`square`)、`9:16` (`portrait`)、`16:9` (`landscape`)、`3:4` (`three-four`)、`4:3` (`four-three`)、`2:3` (`two-three`)、`3:2` (`three-two`)、`4:5` (`four-five`)、`5:4` (`five-four`)、`21:9` (`ultrawide`)、`1:4` (`one-four`)、`4:1` (`four-one`)、`1:8` (`one-eight`)、`8:1` (`eight-one`)。
- **2K / 4K / 8K 策略**：Nano Banana 3（`thinking-{low,medium,high}` / `nano-banana-3`）的 `-2k` 在 Plus+ 且无 `segmentEdits` 时优先走 `ogiZ0b` 原生 2K，失败或 Free 账号自动回退 `SPrCad` 2K；其他图像模型（`BELUGA` / `HARBOR_SEAL` / `GEM_PIX_2`）的 `-2k` 直接走 `SPrCad` 放大；`-4k` 走 `SPrCad`；`-8k` 走 `LcEY2c` 异步放大 + `as29s` 轮询（需 Ultra `PAYGATE_TIER_TIER1P5`）。

### 视频生成

| 模型名称 | 上游模型族 | 能力说明 |
|---|---|---|
| `omni-1.2-flash` / `omni-1.2-flash-{3..15}s-{landscape,portrait}[-360p]` | Omni 1.2 Flash (`macaron_cookie`) | 文生 / 参考图视频（0–3 张图自动切换；3–10s 免费可用，11–15s 需 Plus+，详见 [Flow 官方支持范围](https://support.google.com/flow/answer/16352836?hl=en)）；默认 720p，`-360p` 或 `imageSize: "360p"` 输出 360p |
| `omni-1.2-flash-extend` / `omni-1.2-flash-extend-{3..10}s-{landscape,portrait}[-360p]` | Omni 1.2 Flash (`macaron_cookie_extend`) | 原生音画续写（返回累计成片，自动绑定源账号与 `project_id`）；默认 720p，可选 360p |
| `veo-3.1-lite` / `veo-3.1-lite-{4,6,8}s-{landscape,portrait}` | Veo 3.1 Lite | 文生视频（默认 8 秒横屏） |
| `veo-3.1-lite-i2v-{4,6}s-{landscape,portrait}` | Veo 3.1 Lite | 首帧 / 首尾帧视频 |
| `veo-3.1-lite-r2v-8s-{landscape,portrait}` | Veo 3.1 Lite | 多参考图视频（最多 3 张） |

> **已下线视频模型**：Google Flow 已下线 `veo-3.1-fast`、`veo-3.1-quality`、`veo-3.1-{lite,fast,quality}-extend` 与 `omni-1.1-flash`（以及对应旧版下划线 / 1080p / 4K 变体）。这些模型已从 `/v1/models`、`/v1beta/models` 与 `/v1/models/aliases` 移除；直接调用将返回 HTTP `410`（`DEPRECATED_MODEL_KEY`），提示改用 `omni-1.2-flash` 或 `omni-1.2-flash-extend`。旧版 Veo 3.1 Lite 下划线名（如 `veo_3_1_t2v_lite_*`、`veo_3_1_i2v_lite_*`、`veo_3_1_interpolation_lite_*`）仍保留隐式兼容（不在公开列表展示）。

## 📡 API 使用示例

### 1. Gemini 官方格式（推荐）

支持 `/v1beta/models/{model}:generateContent`、`/models/{model}:generateContent` 及对应 `:streamGenerateContent?alt=sse`，鉴权支持 `Authorization: Bearer`、`x-goog-api-key` 或 `?key=`。完整兼容 `systemInstruction`、`contents[].parts[].{text,inlineData,fileData}`、`generationConfig.imageConfig.{aspectRatio,imageSize,segmentEdits}`、`generationConfig.thinkingConfig.thinkingLevel` 与 `generationConfig.responseMimeType`。

```bash
# 文生图（Thinking + 21:9 + 2K 原生/自动回退）
curl -X POST "http://localhost:8000/v1beta/models/gemini-3.1-flash-image:generateContent" \
  -H "x-goog-api-key: han1234" -H "Content-Type: application/json" \
  -d '{
    "contents": [{"role": "user", "parts": [{"text": "木桌上的红苹果，棚拍极简风格"}]}],
    "generationConfig": {
      "responseModalities": ["IMAGE"],
      "thinkingConfig": {"thinkingLevel": "HIGH"},
      "imageConfig": {"aspectRatio": "21:9", "imageSize": "2K"}
    }
  }'

# 生成分层 SVG（返回 inlineData mimeType=image/svg+xml）
curl -X POST "http://localhost:8000/models/gemini-3.1-flash-image:generateContent" \
  -H "x-goog-api-key: han1234" -H "Content-Type: application/json" \
  -d '{
    "contents": [{"role": "user", "parts": [{"text": "极简几何狐狸矢量徽标"}]}],
    "generationConfig": {"responseMimeType": "image/svg+xml", "imageConfig": {"aspectRatio": "1:1"}}
  }'

# 对象分割 + SegmentEdit 局部编辑（先分割拿 box，再执行 prompt/remove/isolate/preserve/color/move）
curl -X POST "http://localhost:8000/models/gemini-3.1-flash-image:generateContent" \
  -H "x-goog-api-key: han1234" -H "Content-Type: application/json" \
  -d '{
    "contents": [{"role": "user", "parts": [
      {"text": "把汽车改为金属蓝"},
      {"inlineData": {"mimeType": "image/png", "data": "<base64>"}}
    ]}],
    "generationConfig": {"imageConfig": {
      "aspectRatio": "16:9",
      "segmentEdits": [{"segments": [{"box": [220, 140, 780, 860], "label": "car"}], "action": "color", "color": "#1e66f5"}]
    }}
  }'
```

### 2. Flow 图像工具专用 REST 接口

| 接口 | 说明 | 核心请求参数 |
|---|---|---|
| `POST /v1/flow/images/segments` | 对象分割（`CsdYNb`） | `mediaId` 或 `image`，可选 `aspectRatio` |
| `POST /v1/flow/images/decompose-layers` | 图像拆图层（`b7qELb`，Plus+） | `mediaId` 或 `image`，可选 `prompt` / `aspectRatio` |
| `POST /v1/flow/images/svg` | 生成分层 SVG（`NY6MHc`，Plus+） | `prompt`，可选 `aspectRatio` / `mediaId` / `image` / `referenceMediaIds` |
| `GET /v1/flow/images/svg/{media_id}` | 读取分层 SVG 与图层列表（`IeYTke`，Plus+） | 路径参数 `media_id` |
| `POST /v1/flow/images/upsample` | 独立放大（2K/4K 走 `SPrCad`，8K 走 `LcEY2c`） | `mediaId` 或 `image`，`resolution`: `"2k"\|"4k"\|"8k"` |

### 3. OpenAI 兼容格式（`/v1/chat/completions`）

```bash
# 图生图 / 文生图（支持 stream: true 与多轮连续对话）
curl -X POST "http://localhost:8000/v1/chat/completions" \
  -H "Authorization: Bearer han1234" -H "Content-Type: application/json" \
  -d '{
    "model": "gemini-3.1-flash-image-landscape",
    "messages": [{"role": "user", "content": [
      {"type": "text", "text": "转为水彩画风格"},
      {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,<base64>"}}
    ]}],
    "stream": true
  }'

# Omni 1.2 Flash 文生视频。续写时使用 omni-1.2-flash-extend，并通过 image_url 传入 extend://<media_id>。
curl -X POST "http://localhost:8000/v1/chat/completions" \
  -H "Authorization: Bearer han1234" -H "Content-Type: application/json" \
  -d '{
    "model": "omni-1.2-flash-8s-landscape",
    "messages": [{"role": "user", "content": [
      {"type": "text", "text": "一只小猫在草地上追逐蝴蝶"}
    ]}],
    "stream": true
  }'
```

---

## 📄 许可证

本项目采用 MIT 许可证。详见 [LICENSE](LICENSE) 文件。

---

## 🙏 致谢

- [PearNoDec](https://github.com/PearNoDec) 提供的YesCaptcha打码方案
- [raomaiping](https://github.com/raomaiping) 提供的无头打码方案
感谢所有贡献者和使用者的支持！

---

## 📞 联系方式

- 提交 Issue：[GitHub Issues](https://github.com/TheSmallHanCat/flow2api/issues)

---

**⭐ 如果这个项目对你有帮助，请给个 Star！**

## Star History

[![Star History Chart](https://star-history.dera.page/svg?repos=TheSmallHanCat/flow2api&type=date&legend=top-left)](https://star-history.dera.page/#TheSmallHanCat/flow2api&type=date&legend=top-left)

## 👥 贡献者

<a href="https://github.com/TheSmallHanCat/flow2api/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=TheSmallHanCat/flow2api" alt="Contributors" />
</a>
