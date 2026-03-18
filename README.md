# 飞书知识库 PDF 批量导出工具

## 原理

飞书的 PDF 预览使用了 PDF.js，虽然禁用了下载按钮，但 PDF 的完整数据已经加载到浏览器内存中。
通过 `PDFViewerApplication.pdfDocument.getData()` 可以直接从内存中提取原始 PDF 文件。

本工具使用 Playwright 自动化浏览器，批量打开每个 PDF 预览并提取数据。

## 环境准备

```bash
# 1. 安装依赖
pip install playwright

# 2. 安装浏览器（只需执行一次）
playwright install chromium
```

## 使用步骤

### 方案A：全自动（推荐先试这个）

```bash
# ⚠️ 重要：先关闭你正在运行的 Chrome 浏览器！

# 一步到位：自动收集链接 + 自动下载
python feishu_pdf_downloader.py all --start-url "https://electricitymarket.feishu.cn/wiki/YOUR_KB_ID_0"
```

如果你的知识库有多个入口页面，分别执行 collect，链接会累积到 pdf_links.json 中。

### 方案B：半自动（如果自动收集效果不好）

有时飞书的目录树DOM结构复杂，自动收集可能遗漏。这时用半自动方式：

**第一步：手动收集 PDF 链接**

1. 打开每个包含 PDF 的知识库页面
2. 打开 Console（F12）
3. 执行 `manual_collector.py` 中提供的 JS 代码
4. 结果会自动复制到剪贴板
5. 保存为 `collected_1.json`, `collected_2.json` 等文件

**第二步：合并链接**

```bash
python manual_collector.py
# 按提示粘贴每个页面收集到的JSON
```

**第三步：批量下载**

```bash
python feishu_pdf_downloader.py download
```

## 配置说明

打开 `feishu_pdf_downloader.py`，修改顶部的配置区：

| 配置项 | 说明 | 默认值 |
|--------|------|--------|
| `CHROME_USER_DATA_DIR` | Chrome 用户数据目录 | Windows 默认路径 |
| `OUTPUT_DIR` | PDF 保存目录 | `./feishu_pdfs` |
| `PAGE_LOAD_WAIT` | 页面加载等待秒数 | 5 |
| `DOWNLOAD_INTERVAL` | 每个PDF之间的间隔 | 2 |
| `MAX_RETRIES` | 失败重试次数 | 3 |

## 断点续传

下载过程中如果中断（网络问题、被限流等），再次运行 `download` 命令会自动跳过已完成的文件。
进度记录保存在 `feishu_pdfs/_progress.json` 中。

## 常见问题

### Q: 启动浏览器失败？
A: 确保你的 Chrome 浏览器已完全关闭（包括后台进程）。Playwright 需要独占 Chrome 的用户数据目录。

### Q: 登录态丢失？
A: 脚本使用你本地 Chrome 的登录 Cookie。如果提示需要登录，把 `headless` 设为 `False`，手动登录一次即可。

### Q: PDF 预览加载很慢？
A: 增大 `PAGE_LOAD_WAIT` 的值，比如设为 10 秒。

### Q: 某些 PDF 下载失败？
A: 查看 `feishu_downloader.log` 日志文件，失败的文件可以手动在浏览器中用之前验证过的 Console 方法导出。
