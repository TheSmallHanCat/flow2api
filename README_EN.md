# Flow2API

<div align="center">

[![License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.8%2B-blue.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/fastapi-0.119.0-green.svg)](https://fastapi.tiangolo.com/)
[![Docker](https://img.shields.io/badge/docker-supported-blue.svg)](https://www.docker.com/)

**A full-featured OpenAI-compatible API service providing a unified interface for Google Flow**

[简体中文](README.md) | **English**

</div>

## ❤️ Sponsors

<table>
<tr>
<td width="180" align="center" valign="middle">
  <a href="https://useapi.net/docs/api-google-flow-v1?utm_source=flow2api&utm_medium=referral&utm_campaign=flow2api-sponsor">
    <img src="https://useapi.net/assets/images/sponsor/useapi-banner.png" alt="useapi.net" width="150">
  </a>
</td>
<td valign="middle">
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
  Thanks to <a href="https://www.ipwo.net/?ref=githubflow2api"><strong>IPWO</strong></a> for sponsoring this project and providing reliable connectivity for AI applications and automated workflows. IPWO offers over 90 million residential IPs across 195+ countries and regions, with support for HTTP(S) and SOCKS5. Rotating residential proxies are available for a free trial. Static residential proxies start at <strong>¥9.90 per IP per month</strong>. Promo code: <code>0204</code>.<br>Website: <a href="https://www.ipwo.net/?ref=githubflow2api">www.ipwo.net</a>
</td>
</tr>
</table>

## ✨ Core Features

- 🎨 **Full-Spec Image Generation** - Supports all **14 aspect ratios** and **1K / Native 2K (Nano Banana 3, with automatic `SPrCad` fallback on failure or Free accounts) / 4K / 8K (`LcEY2c` async upscaling)**, plus multi-turn conversational image generation and editing
- 🧠 **Thinking & Interactive Local Editing** - Supports Nano Banana 3 Thinking variants (`BELUGA_THINKING_MED` + thinking enum), `thinkingConfig.thinkingLevel`, and 6 `SegmentEdit` actions (`prompt` / `remove` / `isolate` / `preserve` / `color` / `move`)
- 🧩 **Advanced Flow Image Tools** - Supports object segmentation (`CsdYNb`), image layer decomposition (`b7qELb`), and layered SVG generation/retrieval (`NY6MHc` / `IeYTke`)
- 🎬 **Video generation and extension** - Veo 3.1 Lite supports text, a starting image, first and last frames, or multiple reference images. Omni 1.2 Flash generates 3–15 seconds of video from text or images and extends video and audio by 3–10 seconds. Extensions use the original account and `project_id`.
- 🔌 **Dual-Protocol Compatibility** - First-class support for the official **Gemini `generateContent` / `streamGenerateContent`** format (including `responseMimeType: "image/svg+xml"`), while remaining compatible with **OpenAI `/v1/chat/completions`** and dedicated `/v1/flow/images/*` REST endpoints
- 🔄 **Protocol-Level Account & Cookie Maintenance** - Scheduled refresh and validation of full Google/Flow cookies (supporting `hostOnly` and dual-domain scoping, with `browser/personal` fallback), `Free / Plus / Ult / Ultra (TIER1P5)` tier-based routing, real-time VideoFX Credits querying, and load balancing
- 📱 **Bilingual Admin Console & Monitoring** - Built-in Simplified Chinese / English web admin panel (default `admin/admin`), `/test` Model Tester page, proxy support, `/health` health check, and `/metrics` Prometheus metrics

## 🚀 Quick Start

### CAPTCHA Setup

- **Third-Party CAPTCHA Solvers** (recommended with the standard Docker image): [YesCaptcha](https://yescaptcha.com/i/13Xd8K) (supports `RecaptchaV3TaskProxyless` / `M1` / `M1S7` / `M1S9`; `M1S9` recommended by default), [CapSolver](https://dashboard.capsolver.com/passport/register?inviteCode=z95yVf1HvixI), [Captcha.run](https://captcha.run/sso?inviter=36179602-dbd1-4227-8ec8-98f8c0170c59), [2Captcha](https://2captcha.com/auth/register/?from=24953866)
- **Browser-Based CAPTCHA**: Set `browser` / `personal` mode to solve CAPTCHAs locally; Cookie sync extension: [Flow2API-Token-Updater](https://github.com/TheSmallHanCat/Flow2API-Token-Updater)

### Option 1: Docker Deployment (Recommended)

```bash
git clone https://github.com/TheSmallHanCat/flow2api.git
cd flow2api

# Standard mode (with third-party CAPTCHA solver)
docker-compose up -d

# WARP proxy mode
docker-compose -f docker-compose.proxy.yml up -d

# Headed in-container browser CAPTCHA mode (browser / personal, includes Xvfb + Fluxbox, supports INSTALL_PLAYWRIGHT_BROWSERS=true|false)
docker compose -f docker-compose.headed.yml up -d --build
```

> `./tmp:/app/tmp` is mounted by default; setting cache timeout to `0` disables automatic expiration/deletion. In headed mode, you can temporarily switch back to headless via `PERSONAL_BROWSER_HEADLESS=true`.

### Option 2: Local Python Deployment

```bash
git clone https://github.com/TheSmallHanCat/flow2api.git
cd flow2api
python -m venv venv && source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements.txt
python main.py
```

- Admin Console: **http://localhost:8000** (default credentials `admin` / `admin` — change immediately after login)
- Model Tester: **http://localhost:8000/test** | Health Check: `GET /health` | Prometheus: `GET /metrics` | Token Status: `GET /api/tokens`
- The UI supports instant **简体中文 / English** switching in the top-right corner, and the Admin API supports `Accept-Language: zh-CN | en` (locale dictionaries are located in `static/locales/` and `extension/locales.json`).

## 📋 Supported Models

### Image Generation & Image Tools

The following image and image-tool models are currently exposed (supporting **14 aspect ratios** × **`{default 1K, -2k, -4k, -8k}`**); legacy `gemini-3.0-pro-image-*` models remain hidden for backward compatibility, and retired Imagen models have been removed.

| Model Family / Alias | Upstream Mapping | Capabilities & Tier Requirements |
|---|---|---|
| `gemini-3.1-flash-image-{ratio}[-2k\|-4k\|-8k]`<br>Aliases: `gemini-3.1-flash-image` / `nano-banana-2.1` | `BELUGA` | Nano Banana 2.1 (1K/2K: Free; 4K: Pro; 8K: Ultra `TIER1P5`) |
| `gemini-3.1-flash-lite-image-{ratio}[-2k\|-4k\|-8k]`<br>Aliases: `gemini-3.1-flash-lite-image` / `nano-banana-2-lite` | `HARBOR_SEAL` | Nano Banana 2 Lite (same tier requirements as above) |
| `gemini-3.1-flash-image-thinking-{low,medium,high}-{ratio}[-2k\|-4k\|-8k]`<br>Alias: `nano-banana-3` (defaults to `thinking-medium`, configurable via `thinkingLevel`) | `BELUGA_THINKING_MED` + thinking enum | Nano Banana 3 Thinking variants (same tier requirements; Plus+ supports native 2K) |
| `gemini-3.0-pro-image-{ratio}[-2k\|-4k\|-8k]` (hidden) / Alias `nano-banana-pro` | `GEM_PIX_2` | Legacy Nano Banana Pro compatibility |
| `gemini-flow-svg` (or pass `responseMimeType: "image/svg+xml"`) | `NY6MHc` | Layered SVG generation (requires Plus `PAYGATE_TIER_ONE`+) |
| `gemini-flow-layers` / `gemini-flow-segments` | `b7qELb` / `CsdYNb` | Image layer decomposition (Plus+) / Object segmentation (Free+) |

- **14 Aspect Ratios**: `1:1` (`square`), `9:16` (`portrait`), `16:9` (`landscape`), `3:4` (`three-four`), `4:3` (`four-three`), `2:3` (`two-three`), `3:2` (`three-two`), `4:5` (`four-five`), `5:4` (`five-four`), `21:9` (`ultrawide`), `1:4` (`one-four`), `4:1` (`four-one`), `1:8` (`one-eight`), `8:1` (`eight-one`).
- **2K / 4K / 8K Strategy**: For Nano Banana 3 (`thinking-{low,medium,high}` / `nano-banana-3`), `-2k` prefers native 2K via `ogiZ0b` on Plus+ accounts when `segmentEdits` is not set, automatically falling back to `SPrCad` 2K on failure or Free accounts; for other image models (`BELUGA` / `HARBOR_SEAL` / `GEM_PIX_2`), `-2k` goes directly through `SPrCad` upscaling; `-4k` uses `SPrCad`; `-8k` uses `LcEY2c` async upscaling + `as29s` polling (requires Ultra `PAYGATE_TIER_TIER1P5`).

### Video Generation

| Model Name | Upstream Model Family | Capabilities |
|---|---|---|
| `omni-1.2-flash` / `omni-1.2-flash-{3..15}s-{landscape,portrait}[-360p]` | Omni 1.2 Flash (`macaron_cookie`) | Text-to-video / reference-image video (auto-switches for 0–3 images; 3–10s available on Free, 11–15s requires Plus+ — see [official Flow support documentation](https://support.google.com/flow/answer/16352836?hl=en)); defaults to 720p, use `-360p` or `imageSize: "360p"` for 360p |
| `omni-1.2-flash-extend` / `omni-1.2-flash-extend-{3..10}s-{landscape,portrait}[-360p]` | Omni 1.2 Flash (`macaron_cookie_extend`) | Native audio-video extension (returns cumulative video, auto-bound to source account and `project_id`); defaults to 720p, optional 360p |
| `veo-3.1-lite` / `veo-3.1-lite-{4,6,8}s-{landscape,portrait}` | Veo 3.1 Lite | Text-to-video (defaults to 8s landscape) |
| `veo-3.1-lite-i2v-{4,6}s-{landscape,portrait}` | Veo 3.1 Lite | First-frame / first-and-last-frame video |
| `veo-3.1-lite-r2v-8s-{landscape,portrait}` | Veo 3.1 Lite | Multi-reference-image video (up to 3 images) |

> **Retired Video Models**: Google Flow has retired `veo-3.1-fast`, `veo-3.1-quality`, `veo-3.1-{lite,fast,quality}-extend`, and `omni-1.1-flash` (along with legacy underscore / 1080p / 4K variants). These models have been removed from `/v1/models`, `/v1beta/models`, and `/v1/models/aliases`; calling them directly returns HTTP `410` (`DEPRECATED_MODEL_KEY`) with a message suggesting `omni-1.2-flash` or `omni-1.2-flash-extend`. Legacy Veo 3.1 Lite underscore names (such as `veo_3_1_t2v_lite_*`, `veo_3_1_i2v_lite_*`, `veo_3_1_interpolation_lite_*`) remain implicitly supported for backward compatibility (not shown in public model lists).

## 📡 API Usage Examples

### 1. Official Gemini Format (Recommended)

Supports `/v1beta/models/{model}:generateContent`, `/models/{model}:generateContent`, and the corresponding `:streamGenerateContent?alt=sse` endpoints. Authentication supports `Authorization: Bearer`, `x-goog-api-key`, or `?key=`. Fully compatible with `systemInstruction`, `contents[].parts[].{text,inlineData,fileData}`, `generationConfig.imageConfig.{aspectRatio,imageSize,segmentEdits}`, `generationConfig.thinkingConfig.thinkingLevel`, and `generationConfig.responseMimeType`.

```bash
# Text-to-image (Thinking + 21:9 + native 2K / automatic fallback)
curl -X POST "http://localhost:8000/v1beta/models/gemini-3.1-flash-image:generateContent" \
  -H "x-goog-api-key: han1234" -H "Content-Type: application/json" \
  -d '{
    "contents": [{"role": "user", "parts": [{"text": "A red apple on a wooden table, minimalist studio photography"}]}],
    "generationConfig": {
      "responseModalities": ["IMAGE"],
      "thinkingConfig": {"thinkingLevel": "HIGH"},
      "imageConfig": {"aspectRatio": "21:9", "imageSize": "2K"}
    }
  }'

# Layered SVG generation (returns inlineData with mimeType=image/svg+xml)
curl -X POST "http://localhost:8000/models/gemini-3.1-flash-image:generateContent" \
  -H "x-goog-api-key: han1234" -H "Content-Type: application/json" \
  -d '{
    "contents": [{"role": "user", "parts": [{"text": "Minimalist geometric fox vector logo"}]}],
    "generationConfig": {"responseMimeType": "image/svg+xml", "imageConfig": {"aspectRatio": "1:1"}}
  }'

# Object segmentation + SegmentEdit local editing (segment first to get box, then apply prompt/remove/isolate/preserve/color/move)
curl -X POST "http://localhost:8000/models/gemini-3.1-flash-image:generateContent" \
  -H "x-goog-api-key: han1234" -H "Content-Type: application/json" \
  -d '{
    "contents": [{"role": "user", "parts": [
      {"text": "Change the car to metallic blue"},
      {"inlineData": {"mimeType": "image/png", "data": "<base64>"}}
    ]}],
    "generationConfig": {"imageConfig": {
      "aspectRatio": "16:9",
      "segmentEdits": [{"segments": [{"box": [220, 140, 780, 860], "label": "car"}], "action": "color", "color": "#1e66f5"}]
    }}
  }'
```

### 2. Dedicated Flow Image Tool REST Endpoints

| Endpoint | Description | Core Request Parameters |
|---|---|---|
| `POST /v1/flow/images/segments` | Object segmentation (`CsdYNb`) | `mediaId` or `image`, optional `aspectRatio` |
| `POST /v1/flow/images/decompose-layers` | Image layer decomposition (`b7qELb`, Plus+) | `mediaId` or `image`, optional `prompt` / `aspectRatio` |
| `POST /v1/flow/images/svg` | Layered SVG generation (`NY6MHc`, Plus+) | `prompt`, optional `aspectRatio` / `mediaId` / `image` / `referenceMediaIds` |
| `GET /v1/flow/images/svg/{media_id}` | Fetch layered SVG and layer list (`IeYTke`, Plus+) | Path parameter `media_id` |
| `POST /v1/flow/images/upsample` | Standalone upscaling (`SPrCad` for 2K/4K, `LcEY2c` for 8K) | `mediaId` or `image`, `resolution`: `"2k"\|"4k"\|"8k"` |

### 3. OpenAI-Compatible Format (`/v1/chat/completions`)

```bash
# Image-to-image / Text-to-image (supports stream: true and multi-turn conversation)
curl -X POST "http://localhost:8000/v1/chat/completions" \
  -H "Authorization: Bearer han1234" -H "Content-Type: application/json" \
  -d '{
    "model": "gemini-3.1-flash-image-landscape",
    "messages": [{"role": "user", "content": [
      {"type": "text", "text": "Convert to watercolor painting style"},
      {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,<base64>"}}
    ]}],
    "stream": true
  }'

# Omni 1.2 Flash text-to-video. To extend a video, use omni-1.2-flash-extend and pass extend://<media_id> as an image_url.
curl -X POST "http://localhost:8000/v1/chat/completions" \
  -H "Authorization: Bearer han1234" -H "Content-Type: application/json" \
  -d '{
    "model": "omni-1.2-flash-8s-landscape",
    "messages": [{"role": "user", "content": [
      {"type": "text", "text": "A kitten chasing butterflies on a grassy meadow"}
    ]}],
    "stream": true
  }'
```

---

## 📄 License

This project is licensed under the MIT License. See the [LICENSE](LICENSE) file for details.

---

## 🙏 Acknowledgements

- [PearNoDec](https://github.com/PearNoDec) for the YesCaptcha solving integration
- [raomaiping](https://github.com/raomaiping) for the headless browser CAPTCHA solving integration

Thanks to all contributors and users for your support!

---

## 📞 Contact

- Submit an Issue: [GitHub Issues](https://github.com/TheSmallHanCat/flow2api/issues)

---

**⭐ If this project helps you, please consider giving it a Star!**

## Star History

[![Star History Chart](https://star-history.dera.page/svg?repos=TheSmallHanCat/flow2api&type=date&legend=top-left)](https://star-history.dera.page/#TheSmallHanCat/flow2api&type=date&legend=top-left)

## 👥 Contributors

<a href="https://github.com/TheSmallHanCat/flow2api/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=TheSmallHanCat/flow2api" alt="Contributors" />
</a>
