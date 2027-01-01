# SFACG Tools Fork

[SF轻小说](https://book.sfacg.com) 多内容下载器 — 小说 / 漫画 / 有声 / 评论

基于 [light-nook-labs/sfacg_tools](https://github.com/light-nook-labs/sfacg_tools) 开发。在 Windows 上通过[下载脚本](#windows-下载版)启动本地网页。

> [!NOTE]
> 学习项目，仅供学习使用。API 随时变动。

## 功能

- 小说下载（MD 目录，可通过 convert 转 HTML/EPUB/PDF）
- 漫画下载（JPG 目录，可通过 convert 转 HTML/EPUB/PDF）
- 有声小说下载（MP3 目录）
- 评论下载（长评 + 回复）
- 搜索小说/漫画（关键词搜索、相关推荐、作者作品）
- VIP 章节处理（OCR / LLM 纠错）
- Cookie 持久化登录
- 多线程并发下载
- LoLoBun 英文站支持（小说 + 漫画）

## Python API 环境

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
uv sync

# 可选：OCR 支持（CPU）
uv sync --extra ocr
```

Windows NVIDIA 显卡的安装步骤见 [GPU 加速](#gpu-加速)。

> [!TIP]
> 配置文件 `.env` 可从 `.sample.env` 复制：`cp .sample.env .env`

## Windows 下载版

在 GitHub 点击 **Code → Download ZIP**，解压程序目录后，双击 `start_cpu.cmd` 或 `start_nvidia.cmd`。第一次运行会联网下载固定的 Python 3.12.16 x64、`uv` 和对应依赖，安装到程序目录的 `.windows-env`，然后打开本地网页。两种环境分别保存，之后双击同一个脚本可直接启动。NVIDIA 版需要兼容的显卡和驱动。RapidOCR 安装包内置识别模型。

下载时优先使用国内镜像。镜像缺少对应文件或下载失败时，脚本会尝试 Astral 或 PyPI 官方源。安装中断后，重新运行同一个脚本，已缓存的文件会继续使用。脚本使用随项目下载的解释器，无需提前安装 Python、`uv` 或手动解压环境。

## 本地网页

服务启动后会自动打开 [本地下载页](http://127.0.0.1:8765/)。在启动窗口按 `Ctrl+C` 可停止服务。

若已按上面的 Python API 安装步骤创建 `.venv`，也可在项目目录手动运行以下命令。

```powershell
.\.venv\Scripts\python.exe -m sfacglib.web
```

输入菠萝包作品链接或书籍 ID，可指定全书章节序号范围并导出 TXT、EPUB。网页显示下载、识别和导出进度。文件写入 `output/web/<书籍 ID>/<任务 ID>/`。如端口已被占用，可以加 `--port 8766`。

下载前可点击「预览章节」，对照目录序号、作者写在标题中的章号和原始标题，并在列表中点击「起始」或「结束」填写下载范围。预览只读取官网目录，作者没有标章号的条目仍占一个目录位置。

章节下载保留官网目录里的原始链接。旧项目重试时，程序重新读取一次目录，按章节 ID 为待下载的旧记录补齐链接和 VIP 标记。

小说 EPUB 每章使用独立的正文文件，阅读目录按「卷 → 章」分组，方便 EPUB-Illustrator 按章导入。普通章和图文章的插图会嵌入原位置，可离线阅读。需识字的 VIP GIF 章节以 OCR 正文导出。个别插图下载失败时，程序会记录警告并保留原链接。旧项目可用本地章节文件重新导出这种结构。

TXT 导出会跳过正文中的插图引用，保留插图前后的文字。TXT 使用 `第249章 一部分诉苦` 一类可供 EPUB-Illustrator 识别的标题。原有章号优先，缺少章号时使用全书目录序号，卷名保留在目录数据中。

批量处理时，下载、识图和纠错可以同时处理不同章节。OCR 默认同时处理 4 章（可调 1–16），共用一个模型实例。待识图和待纠错队列默认各能等待 8 章，可分别设置为 1–256。队列满时上游会暂停接收新章节。网页显示正在识图的章节、两个队列的用量和正在纠错的数量。

「章节下载间隔」默认 0 秒，可设为 0–60 秒，预留按需调整下载节奏的功能。当前章节下载结束后，等待设置的时间再开始下一章，等待期间可以继续识图和纠错。浏览器会记住这项设置，项目重试也使用输入框中的当前值。

「每下载多少章更换 HTTP 会话」默认 39，可设为 1–10000，0 表示关闭。每成功下载 N 章，在下一章下载前重建公开和登录会话，并保留登录会话的凭证。跳过章节和直接读取本地文件的识图、纠错不计数。新任务和重试任务从零计数，重试使用网页当前设置。网页会记住设置并显示已更换次数。实测连续下载到第 40 章时会触发滑动验证。

网页首次使用时默认只勾选 EPUB，并开启「识别已购 GIF 章节」。已保存的个人设置会优先恢复。

章节请求收到 HTTP 429 时，任务会停止安排后续章节，并在网站提供等待时间时显示重试提示。也可以在「任务进度」中点击「中断任务」，已开始的操作会收尾并保存进度。之后可在「项目管理」重试未完成章节。

「网站返回的 429 详情」显示本轮发到了第几个章节下载任务、限流相关响应头，以及从响应正文提取的简短提示。项目管理可查看该项目最近一次章节 429 的详情。

章节下载失败时，可在「项目管理」展开该章的「下载诊断」，查看章节地址、响应状态、内容类型和网页提示。若 VIP 图片接口返回较小的 PNG、JPEG 或 WebP，程序会保存可查看的 PNG 预览。旧失败记录可以通过重试未完成章节补充诊断。

展开「项目管理」可打开已有项目的导出文件，查看每章失败的阶段和原因，并单独重试或重试全部。下载失败会重新下载，识图失败会优先读取已保存的 GIF，纠错失败会读取原始 OCR。重试结束后，导出文件按原目录顺序重新生成。旧项目根据现存目录和文件推断未完成章节，已经从旧目录中移除的章节无法自动补回。点击「删除项目」并确认后，会删除这一次任务的章节文件和导出文件。

「删除全部项目」会在确认后永久删除网页项目列表中的所有项目，包括章节文件、导出文件和重试记录。下载或重试期间无法删除项目。

- **菠萝包账号**：展开账号面板即可粘贴 Cookie 并验证登录。可展开「如何获取 Cookie」，按五步图解从浏览器的「网络」面板复制 Cookie。验证后可勾选「识别已购 GIF 章节」。
- **大模型纠错**：填入 OpenAI 兼容接口的 API 基础地址、模型名称和 API Key，再点击「测试模型连接」。测试只发送示例文字。勾选「用大模型纠正 OCR 错字」后，模型服务才会收到需要纠错的章节文字。纠错失败会导出原始 OCR，成功时原始 OCR 另存为 `.raw.txt`。
- **OCR 推理设备**可选自动、CPU 或 GPU（NVIDIA CUDA）。自动模式优先尝试 CUDA，CUDA 初始化失败时用 CPU。手动选 GPU 时，CUDA 不可用会提示原因。任务进度显示实际使用的推理后端。
- **批量纠错**默认手动 8 路。手动可填 1–256，作为起始并发和上限。自动从 4 路开始，每累计当前档位数量的成功纠错就翻倍，最高 32 路。两种模式遇到纠错错误时都按「并发数除以 2 取整再加 1」调整，后续成功后可以恢复。每章优先整体发送，只在接口返回长度限制时分段重试。导出按原目录顺序。
- **自动填写**：同一浏览器会恢复上次的作品链接、章节范围、导出格式、识别选项，以及上次验证通过的模型地址和名称。勾选「记住菠萝包登录」或「记住 API Key」后，通过验证的凭证会用当前 Windows 用户的系统凭证保护保存到 `.cache/web-credentials/`，重启后可留空复用。取消勾选会清除对应的已保存凭证。`.env` 配置也可继续使用。

### Edge 扩展

1. 在 Edge 打开 `edge://extensions`，开启「开发人员模式」，点击「加载解压缩的扩展」，选择项目下的 `edge_extension` 文件夹。
2. 用日常的 Edge 配置文件登录菠萝包官网。在同一个配置文件打开下载器首页 `http://127.0.0.1:8765/`。使用其他服务端口时打开对应的首页地址。
3. 在该标签页点工具栏的「菠萝包登录导入」扩展，再点「导入当前登录」。首次按 Edge 提示授权。

扩展只在你点击导入时读取菠萝包通行证站点可用的 Cookie，并将其提交到当前本机下载器，验证通过后网页显示账号状态。

## Python API

### 下载小说

```python
from sfacglib.novel import Novel
from sfacglib.fetcher import Fetcher
from sfacglib.utils.convert import convert

fetcher = Fetcher()
fetcher.auto_auth()  # 手动认证，非必须

novel = Novel(43708, output_dir='./output/', fetcher=fetcher)
# __init__ 调用 setup() 获取首页 + 目录，生成 catalog.json
# setup() 返回 True 表示成功，False 表示失败（会抛出 InvalidNovelError）
novel.download()                  # 下载所有章节为 .md
novel.download(ext='epub')        # 下载后转换为 epub

# 下载单卷
vol = novel.create_vol(1)
vol.download(novel.dir_path)

# 下载单章
chapter = vol.create_chapter(3)
chapter.download(save_path)

# 下载评论
review = novel.create_review()
review.download()
```

### 下载漫画

```python
from sfacglib.comic import Comic

comic = Comic('LYZJ', output_dir='./output/', fetcher=fetcher)
comic.download()                  # 下载所有章节图片为 .jpg
comic.download(ext='html')        # 下载后转换为 html
```

### 下载有声小说

```python
from sfacglib.audio import Audio

audio = Audio(153, output_dir='./output/', fetcher=fetcher)
audio.download()                  # 下载所有章节为 .mp3
```

### 格式转换

```python
from sfacglib.utils.convert import convert

convert('output/小说目录', formats=['html', 'epub', 'txt'])
convert('output/漫画目录', formats=['html', 'epub', 'pdf'])
```

> [!NOTE]
> 漫画的 HTML 默认使用外部图片链接。EPUB/PDF 仅支持页漫（宽高比相近），条漫会自动跳过。

### 下载 LoLoBun 英文小说

```python
from sfacglib.lolobun_novel import LoLoBunNovel

novel = LoLoBunNovel(5320265, output_dir='./output/')
novel.download()                  # 下载所有章节为 .md
novel.download(ext='epub')        # 下载后转换为 epub
```

### 下载 LoLoBun 英文漫画

```python
from sfacglib.lolobun_comic import LoLoBunComic

comic = LoLoBunComic(20106, output_dir='./output/')
comic.download()                  # 下载所有章节图片为 .jpg
comic.download(ext='html')        # 下载后转换为 html
```

### 搜索

```python
from sfacglib.search import search, search_novel_api, get_related, get_author_works

results = search('魔法少女')              # HTML 搜索
results = search_novel_api('转生')        # JSON API（带评分）
results = get_related('43708')            # 相关推荐
results = get_author_works('43708')       # 作者作品

for r in results:
    print(r.id, r.title, r.author, r.url, r.score)
```

## 登录

SFACG 需要 Cookie 登录：

1. 浏览器打开 https://book.sfacg.com/ 并登录
2. F12 → Network → 刷新页面 → 复制任意请求的 `Cookie` 头
3. 写入 `.env` 文件的 `COOKIE=` 字段

> [!NOTE]
> Cookie 文件存储在 `~/.config/sfacg/.cookies.json`，权限为 `0600`（仅当前用户可读写）。
> 验证使用 `passport.sfacg.com/Ajax/GetLoginInfo.ashx` API，PC 站用户信息通过 AJAX 加载，不在 HTML 中。

## ChatBot Agent

`ocr/chatbot.py` 实现了一个 Agent（不仅仅是聊天机器人），可以通过自然语言理解意图，自动执行简单任务。

```python
from sfacglib.ocr import ChatBot, interactive_chat

# 交互式聊天
interactive_chat()

# 纠错 OCR 文本
bot = ChatBot()
bot.correct_ocr_file('input.txt', 'output.txt', context='玄幻小说')
```

## VIP 章节与 OCR

目录记录章节的原始链接、VIP 标记（`is_vip`）和是否走 GIF 识字流程（`is_gif`）。

| 章节类型 | 下载方式 | 导出方式 |
|------|---------|---------|
| 免费章 | 打开官网原链接，读取 HTML 正文 | 提取文字，EPUB 保留插图 |
| 带插图标记的 VIP 章 | 使用登录会话打开官网原链接，读取 HTML 正文 | 提取文字，EPUB 保留插图 |
| 无插图标记的 VIP 章 | 使用登录会话请求正文 GIF | 校验 GIF 后用 OCR 提取文字 |

「识别已购 GIF 章节」控制 GIF 下载和识字。读取带插图标记的 VIP 网页也需要有效登录。

### OCR 处理方式（仅加密 VIP 需要）

| 方式 | 2014 低配 PC | 现代 PC | 输出 | 适用场景 |
|------|-------------|---------|------|----------|
| 本地 OCR | ~39s | ~5s | 文本 | 需要文字版 |
| OCR + LLM 纠正 | ~66s | ~30s | 纠正文本 | 高质量需求 |

### GPU 加速

GIF 识别会先在检测到的浅橙色水印区域抑制浅色像素，再切分正文行。

行识别使用 RapidOCR 3.10.1 自带的中文版 PP-OCRv6 Small。项目默认设置 `OCR_USE_PREPROCESS_IMG=false`，让裁好的长文字行跳过全局缩放。可在 `.env` 中调整此项。

在 Windows 上使用支持 CUDA 13 的 NVIDIA 驱动。以下命令将 CUDA 和 cuDNN 运行库装入项目的 `.venv`。`ocr` 安装选项默认包含 CPU 版 ONNX Runtime。GPU 安装时跳过 CPU 版，再安装提供同名 Python 模块的 GPU 版。

```powershell
uv sync --locked --no-dev --extra ocr --no-install-package onnxruntime
uv pip uninstall --python .\.venv\Scripts\python.exe onnxruntime
uv pip install --reinstall-package onnxruntime-gpu --python .\.venv\Scripts\python.exe "onnxruntime-gpu[cuda,cudnn]==1.32.0"
```

通过 `.\.venv\Scripts\python.exe` 或 `uv run --no-sync python` 运行项目，避免自动同步重新装入 CPU 版。OCR 会在初始化时加载 CUDA 和 cuDNN 运行库。

## 配置文件

所有持久化配置存储在 `~/.config/sfacg/`：

| 文件 | 说明 |
|------|------|
| `selectors.toml` | CSS 选择器（失效时更新即可，无需改代码） |
| `audiobooks.json` | 有声小说目录缓存 |
| `.cookies.json` | 登录 Cookie（0600 权限） |

包目录中保留 `selectors.toml` 和 `audiobooks.json` 的副本作为备用值，首次运行时自动迁移到配置目录。

## 配置

配置使用 `pydantic-settings`，自动从 `.env` 加载：

```python
from sfacglib.config import settings

print(settings.chatbot_model)
print(settings.llm_api_key)
```

## 项目结构

```
sfacglib/
  base.py           # 抽象基类：Container, Section, Item
  config.py         # 集中常量 + Pydantic Settings + 配置目录迁移
  fetcher.py        # HTTP 请求（轮换 UA、重试、限速、双会话认证）
  auth.py           # Cookie 管理（GetLoginInfo API 验证）
  web-cookie-guide.png # 手动复制 Cookie 的脱敏配图
  web.py            # 本地下载与导出服务
  web.html          # 本地下载页
  web_projects.py   # 下载项目、重试与导出记录
  web_credentials.py # 使用 Windows 用户凭证保护保存网页登录和 API Key
  web_projects.py   # 下载项目记录、失败重试检查点与删除项目
  selectors.py      # CSS 选择器注册表（tomllib）
  selectors.toml    # CSS 选择器定义（备用副本）
  novel.py          # 小说下载器（Novel/NovelVolume/NovelChapter/ReviewComment/Review）
  comic.py          # 漫画下载器（Comic/ComicChapter/ComicPage）
  audio.py          # 有声下载器（Audio/AudioVolume/AudioChapter）
  lolobun_novel.py  # LoLoBun 英文小说下载器（LoLoBunNovel/LoLoBunNovelChapter）
  lolobun_comic.py  # LoLoBun 英文漫画下载器（LoLoBunComic/LoLoBunComicChapter）
  audiobooks.json   # 有声目录缓存（备用副本）
  search.py         # 搜索 API（关键词、相关推荐、作者作品）
  nlp.py            # NLP 后处理（合并断行）
  utils/            # 共享工具
    __init__.py     # sanitize_filename, fix_url_protocol, validate_gif, run_tasks, load_json, save_json
    json.py         # JSON 文件工具（load_json, save_json）
    convert.py      # 格式转换（小说/漫画 → HTML/EPUB/PDF/TXT）
    epub.py         # EPUB 生成
  ocr/              # OCR 包
    __init__.py     # 导出 ChatBot, ocr_gif, remove_pinyin 等
    engine.py       # OCR 引擎（RapidOCR、去拼音、rec_only、并行、GPU 自动检测）
    chatbot.py      # Agent（tool calling、OCR 纠错）

scripts/
  check_docs.py     # 验证 AGENTS.md 和 README.md 与代码同步
  install_windows.ps1 # 下载 Windows 版固定运行环境
  windows-nvidia.txt  # 固定 NVIDIA 运行库和文件校验值

start_cpu.cmd       # 下载并启动 CPU 版
start_nvidia.cmd    # 下载并启动 NVIDIA 版
opencode.json       # opencode 项目配置
.env                # 配置（Cookie、Chatbot API）
```

## 三层抽象

| 内容 | Container | Section | Item |
|------|-----------|---------|------|
| 小说 | Novel | NovelVolume | NovelChapter |
| 漫画 | Comic | (flat, chapters as sections) | (pages fetched dynamically) |
| 有声 | Audio | AudioVolume | AudioChapter |
| 书评 | Review | (flat, comments as sections) | (reviews downloaded directly) |
| LoLoBun 小说 | LoLoBunNovel | LoLoBunNovelVolume | LoLoBunNovelChapter |
| LoLoBun 漫画 | LoLoBunComic | (flat, chapters as sections) | (pages fetched via API) |

### catalog.json 结构

```json
{
  "id": "43708",
  "title": "小说标题",
  "author": "作者名",
  "cover": "https://...",
  "cover_file": "cover.jpg",
  "info_file": "info.md",
  "sections": [
    {
      "idx": 1,
      "title": "第一卷",
      "vol_id": 12345,
      "dir": "vol_001_第一卷",
      "items": [
        {
          "idx": 1,
          "title": "第一章",
          "chapter_id": 67890,
          "is_gif": false,
          "file": "vol_001_第一卷/ch_001_第一章.md"
        }
      ]
    }
  ]
}
```

有声小说的 catalog 额外包含 `mp3_url` 字段（setup 时预取）：

```json
{
  "id": "19",
  "title": "公会看板娘之野望",
  "cover": "https://rss.sfacg.com/web/audio/images/albumCover/...",
  "cover_file": "cover.jpg",
  "sections": [
    {
      "idx": 1,
      "title": "第一卷 日渐丰富的日常",
      "dir": "sec_001_第一卷_日渐丰富的日常",
      "items": [
        {
          "idx": 1,
          "title": "1. 失业人士(哑巴)",
          "url": "https://m.sfacg.com/a/699/",
          "mp3_url": "https://rss.sfacg.com/web/audio/files/19/xxx.mp3",
          "file": "sec_001_第一卷_日渐丰富的日常/item_001_1._失业人士(哑巴).mp3"
        }
      ]
    }
  ]
}
```

漫画的 catalog 额外包含 `image_urls` 字段（setup 时预取，用于 HTML 外部链接）：

```json
{
  "id": "LYZJ",
  "title": "落樱之剑",
  "author": "作者名",
  "cover": "https://...",
  "cover_file": "cover.jpg",
  "description": "漫画简介...",
  "sections": [
    {
      "idx": 1,
      "title": "第1话",
      "chapter_url": "https://manhua.sfacg.com/mh/LYZJ/3876/",
      "dir": "ch_001_第1话",
      "image_urls": [
        "https://coldpic.sfacg.com/Pic/OnlineComic4/LYZJ/ZP/001/001_xxx.jpg",
        "https://coldpic.sfacg.com/Pic/OnlineComic4/LYZJ/ZP/001/002_xxx.jpg"
      ]
    }
  ]
}
```

### 目录结构

```
{title}/
  catalog.json          # 元数据 + 嵌套章节映射
  info.md               # 简介信息（仅小说/漫画）
  sec_{idx}_{name}/     # 卷/章目录
    ch_{idx}_{name}.md  # 章节文件（小说）
    item_{idx}_{name}.mp3  # 音频文件（有声）
```

## License

本项目用于技术学习，请遵守 [SF轻小说](https://book.sfacg.com) 的规章制度。
