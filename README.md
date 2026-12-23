# 广学英语（Guangxue English）

“广学英语”项目旨在“选词填空”的基础上，支持导入自定义词库功能，为用户提供更加多样化、高效的学习英语方法。

目前打算支持以下功能：

- 每个用户可以添加一个词库，给词库里的每一个单词打一个 tag，表示自己对这个单词掌握不足的知识点。（比如一词多义、形式变形等）
- 根据用户的词库生成一些题目(利用AI)和游戏，比如选词填空、完型填空、翻译等等。

目前专注于背单词与 AI 出题；作文积累功能已独立为「作文积累本」项目（https://writing.gxwtf.cn）。

# 本地运行方法

- 拉取项目。
- 下载 [词典](https://github.com/skywind3000/ECDICT/blob/master/ecdict.csv) 文件并保存到 `./src/dict` 目录下。
- 根据 `.env.example` 配置本地环境，使用开发用数据库和密钥。
- 拍照识词设 `PHOTO_WORD_OCR_V2=1`。已有本机服务时配置 `OCR_SERVICE_URL=http://127.0.0.1:39821`。若希望首次识别时由 Web 启动本地 CPU 进程，请留空服务地址并安装依赖。
- 同一本机服务还提供 `POST /text`（整页印刷文字识别，按阅读顺序返回文本，支持双栏），供广学背多分导入图片时复用。

```bash
cd paddleocr-service
python3 -m venv --copies venv
venv/bin/python -m pip install -r requirements-v2.txt
cd ..
```

本地进程使用 `OCR_V2_DET_MODEL`、`OCR_V2_REC_MODEL` 和 `OCR_V2_LATIN_REC_MODEL` 指定 PP-OCRv5 的检测、英文和拉丁字母 ONNX 模型，详见[开发环境](https://dev.gxwtf.cn/#/gxenglish/setup.md)。

- 使用 `pnpm dev` 开发。仅在本地验证生产构建时运行下列命令。

```bash
pnpm build && pnpm start
```

## 服务器发布与回滚

生产使用统一部署器。清单项目 `gxenglish` 同时管理 Web 和常驻的 `gxenglish-ocr.service`。每次构建把 Python 入口、OCR 模块及校验过的 `ocr_glyphs.onnx` 打包到 `.next/ocr.pyz`，两个服务随同一份快照切换。三个 PP-OCRv5 模型和独立的 CUDA 环境在 `~/gxenglish-ocr-runtime/current`。识别包内的字形模型由构建和启动流程分别核对 SHA-256，随 Web 一起回滚。

```bash
gxdeploy log | tail -3
gxdeploy build gxenglish
gxdeploy deploy gxenglish
gxdeploy list | grep gxenglish
gxdeploy smoke gxenglish
```

发布前请确认最近 30 分钟内没有其他项目部署。发布和回滚会运行识别冒烟，单独的 `smoke` 只检查网页。仅在上一个可用快照包含 OCR 包时使用 `gxdeploy rollback gxenglish`。安装步骤与环境配置见[部署文档](https://dev.gxwtf.cn/#/gxenglish/deployment.md)。

## 接口说明

「作文积累本」已从本项目独立为单独项目，原先的 `GET /api/writing-entries` 接口随之迁出：

- 生产地址：<https://writing.gxwtf.cn>
- 开发文档：<https://dev.gxwtf.cn/#/writing/>

> 本项目现在只包含「单词本」与「题目列表」两大功能；如需作文积累数据，请访问新项目。

## SSO 认证原理（前端应用）

本项目前端应用使用 **广学统一认证系统** (`account.gxwtf.cn`) 作为单点登录（SSO）服务，采用 **iron-session** 加密 Cookie 方案。

### 认证流程

```
┌─────────┐                   ┌──────────────┐                   ┌─────────────┐
│ 用户    │                   │ 应用系统     │                   │ SSO 服务    │
└────┬────┘                   └──────┬───────┘                   └──────┬──────┘
     │                               │                                  │
     │ 1. 访问应用                   │                                  │
     │ ─────────────────────────────>│                                  │
     │                               │                                  │
     │                               │ 2. 检查 iron-session             │
     │                               │ ───────> 未认证                  │
     │                               │                                  │
     │                               │ 3. 重定向到 SSO 登录页           │
     │                               │ ───────────────────────────────>│
     │                               │                                  │
     │ 4. 用户在 SSO 登录            │                                  │
     │ ─────────────────────────────────────────────────────────────>│
     │                               │                                  │
     │                               │ 5. SSO 回调并携带 token          │
     │                               │ <───────────────────────────────│
     │                               │                                  │
     │                               │ 6. 后端验证 token                │
     │                               │ ───────────────────────────────>│
     │                               │                                  │
     │                               │ 7. 返回用户信息                  │
     │                               │ <───────────────────────────────│
     │                               │                                  │
     │                               │ 8. iron-session 加密存储         │
     │                               │ ───────> 加密 Cookie             │
     │                               │                                  │
     │ 9. 登录成功                   │                                  │
     │ <─────────────────────────────│                                  │
     │                               │                                  │
```

### iron-session 加密机制

前端应用使用 **iron-session** 库对用户数据进行加密存储：

1. **加密 Cookie**：用户信息用 SECRET_COOKIE_PASSWORD 加密后存储在 cookie
2. **防篡改**：用户无法解密或篡改加密的 session 数据
3. **安全性高**：即使 cookie 被窃取，也无法获取用户明文信息
4. **无需服务端存储**：加密数据存储在客户端，减少服务端负担

### 认证方式

本项目前端应用使用 **广学统一认证系统**（`account.gxwtf.cn`）SSO + iron-session 加密 Cookie 进行身份认证。
作文积累 API 迁出后，本项目不再提供对外的 Bearer API Key 接口。
