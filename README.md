# Comic Localizer

A local CLI for translating image-based comics into Simplified Chinese. It detects white speech balloons, reads vertical Chinese text, and places translations back on the original page. A browser dashboard tracks page-by-page progress, and a review page links each text version to its source position.

[中文说明](#中文说明) · [Example image](examples/demo.png) · [Codex Skill](.agents/skills/comic-localizer/SKILL.md)

## Quick start

Use Python 3.11 or later and install a font that covers Simplified Chinese, such as Noto Sans CJK SC. From the repository root, run:

```sh
python -m pip install .
```

In one terminal, start the local dashboard:

```sh
comic-localizer watch work/demo --open
```

In another terminal, run OCR on the included synthetic example and export a translation patch:

```sh
comic-localizer prepare examples/demo.png work/demo
comic-localizer text work/demo --version ai -o work/translation.json
```

Open `work/translation.json`. Find each region ID under `pages` and enter its translation under `changes`. For example:

```json
{
  "p0001-b001": "大家好！今天去哪儿？",
  "p0001-b002": "先吃饭，再去爬山。"
}
```

Keep the patch's job ID, revision, and version. Apply the patch and render the PDF:

```sh
comic-localizer apply work/demo work/translation.json
comic-localizer render work/demo
```

The review page is `work/demo/review.html` and the output is `work/demo/translated.pdf`. First-time OCR may download model weights. Use `prepare --rec-model PATH` for an existing PP-OCRv5 recognition model or `render --font PATH` to select a font.

## Workflow

| Command | What it does |
| --- | --- |
| `pages SOURCE` | Lists image positions for an image-based MOBI, one image, or a directory of images. |
| `prepare SOURCE JOB [--pages 1,3-5]` | Saves original images, detected regions, masks, OCR text, and source coordinates. |
| `text JOB --version ai [--pages 1-5]` | Exports a patch for an AI or human translator. Use `--version machine` for machine output from another service. |
| `apply JOB PATCH.json` | Imports translations by region ID. A stale revision is rejected. |
| `review JOB` | Regenerates the searchable review page. Select a region to see its location on the original image. |
| `render JOB` | Renders a PDF from the cached geometry. Use `--pages` for selected pages or `--version machine` / `--version ai` for comparison. |
| `watch JOB` | Serves live progress on loopback. It can start before the job exists. |

The archive keeps OCR, machine translation, AI translation, and editorial corrections in separate fields. Rendering uses the first available version in this order: editorial correction, AI translation, machine translation. A region with no translation keeps its original pixels. If the lettering does not fit, the render report gives the region ID for review.

Detection and lettering are designed for white balloons with vertical Chinese text. Stylized sound effects and text drawn into the artwork may require separate editing. MOBI page numbers refer to extracted image order. Use `pages` to check record numbers and `prepare --mobi-page PRINTED_PAGE:RECORD` when explicit labels are useful.

OCR, review, and PDF rendering run locally. The optional `translate JOB --provider google-web` command uses an experimental Google web endpoint and sends OCR text to that service. The AI version uses the patch workflow, so any translator can supply it.

## 中文说明

Comic Localizer 把图片型漫画整理成可校对的逐框记录，再把简体译文按原位置排回 PDF。仓库附带一张自制示例图，可按上面的命令走完整流程。

- **逐框校对**。`archive.json` 保存 OCR、机翻、AI 重译和修正稿，并记录框编号、原图及像素坐标。`review.html` 可以搜索任意版本并高亮原图位置。修改后导出补丁，再用 `apply` 导入。
- **局部重出**。`comic-localizer render work/demo --pages 1 -o work/preview.pdf` 可以只渲染改过的页。修改译文后可复用原图、框坐标和遮罩。
- **实时看板**。`watch` 仅监听本机。代码自动记录每页的提取、定位、OCR、机翻、AI 重译和回填进度。AI 批次在导出文本时开始计入进度，导入译稿后更新结果。
- **Codex Skill**。仓库包含 [comic-localizer Skill](.agents/skills/comic-localizer/SKILL.md)，用来启动看板、按批翻译和生成对照 PDF。CLI 可以独立运行。

## License / 许可证

[MIT](LICENSE)
