"""
飞书知识库 PDF 批量导出工具 (v3)
================================
改进：
  - 支持手动指定多个页面URL
  - 自动滚动页面加载所有内容
  - 改进 PDF 附件点击逻辑
"""

import argparse
import json
import os
import re
import sys
import time
import logging
import base64
from urllib.parse import urlparse

# ============================================================
# 配置区
# ============================================================

CDP_URL = "http://127.0.0.1:9222"
OUTPUT_DIR = "./feishu_pdfs"
EXPORT_DIR = "./feishu_export"
LINKS_FILE = "./pdf_links.json"
PAGE_LOAD_WAIT = 3        # 页面导航后等待（秒）
PREVIEW_TIMEOUT = 10000   # 等待预览 iframe 出现的最长时间（ms）
PDF_READY_TIMEOUT = 15000 # 等待 PDFViewerApplication 就绪的最长时间（ms）
DOWNLOAD_INTERVAL = 1     # 每个 PDF 之间的间隔（秒）
MAX_RETRIES = 3

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler("feishu_downloader.log", encoding="utf-8"),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)


def connect_browser(playwright):
    """连接到已打开的 Chrome"""
    try:
        browser = playwright.chromium.connect_over_cdp(CDP_URL)
        logger.info("成功连接到 Chrome！")
        return browser
    except Exception as e:
        logger.error(f"连接失败: {e}")
        logger.info('请确保 Chrome 已用调试模式启动：')
        logger.info('"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe" --remote-debugging-port=9222 --user-data-dir="C:\\Users\\1\\AppData\\Local\\Google\\Chrome\\User Data"')
        return None


def clean_page_title(raw_title: str) -> str:
    """去除飞书标题里的零宽字符和尾部说明文字"""
    cleaned = re.sub(r'[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff\u00ad]', '', raw_title)
    cleaned = re.sub(r'\s*[-–]\s*(飞书云文档|Feishu|Lark).*$', '', cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def wait_for_preview_frame(page, timeout_ms: int = PREVIEW_TIMEOUT):
    """已废弃，保留兼容性"""
    deadline = time.time() + timeout_ms / 1000
    while time.time() < deadline:
        for frame in page.frames:
            url = frame.url or ""
            name = frame.name or ""
            if "internal-api-drive-stream" in url or "preview_tpl" in name:
                return frame
        page.wait_for_timeout(200)
    return None


COLLECT_PDF_JS = """() => {
    const results = [];
    const allElements = document.querySelectorAll('*');
    for (const el of allElements) {
        const text = el.textContent.trim();
        if (!text.toLowerCase().includes('.pdf')) continue;
        const firstLine = text.split('\\n')[0].trim();
        if (!firstLine.toLowerCase().includes('.pdf')) continue;
        if (firstLine.length > 200) continue;
        const childEls = el.querySelectorAll('*');
        if (childEls.length > 20) continue;
        results.push({
            name: firstLine,
            href: el.href || el.closest('a')?.href || '',
            tag: el.tagName,
        });
    }
    return results;
}"""

# 滚动过程中收集图片 blockId → {src, alt}
COLLECT_IMAGE_JS = """() => {
    const results = [];
    for (const el of document.querySelectorAll('[data-block-type="image"]')) {
        const blockId = el.getAttribute('data-block-id') || '';
        if (!blockId) continue;
        const img = el.querySelector('img');
        if (!img) continue;
        const src = img.src
            || img.getAttribute('data-src')
            || img.getAttribute('data-origin-src')
            || img.getAttribute('data-lazyload') || '';
        if (!src || src.startsWith('data:') || src.startsWith('blob:')) continue;
        results.push({ blockId, src, alt: img.alt || '' });
    }
    return results;
}"""

EXTRACT_CONTENT_JS = """(imageMap) => {
    // imageMap: { blockId -> { src, alt } }，由 Python 在滚动时收集传入
    imageMap = imageMap || {};
    const CONTENT_TYPES = new Set([
        'paragraph','text','heading1','heading2','heading3','heading4','heading5','heading6',
        'bullet','ordered','todo','code','quote','divider','image','file','table','callout'
    ]);
    const images = [];
    const pdfs = [];
    const seenBlockId = new Set();
    const seenPdf = new Set();
    const lines = [];
    let imgCounter = 0;

    // 清理飞书标题里的零宽字符
    let title = document.title
        .replace(/[\\u200b-\\u200f\\u202a-\\u202e\\u2060-\\u2064\\ufeff]/g, '')
        .replace(/\\s*[-–]\\s*(飞书云文档|Feishu|Lark).*$/i, '').trim();
    if (!title) title = document.querySelector('h1')?.textContent?.trim() || 'Untitled';

    const container = document.querySelector('[class*="bear-web-x-container"]')
        || document.querySelector('[class*="doc-render"]')
        || document.querySelector('[class*="doc-content"]')
        || document.body;

    function getInlineText(el) {
        let out = '';
        for (const node of el.childNodes) {
            if (node.nodeType === 3) { out += node.textContent; continue; }
            if (node.nodeType !== 1) continue;
            const t = node.tagName.toLowerCase();
            if (t === 'script' || t === 'style') continue;
            if (t === 'br') { out += '\\n'; continue; }
            const cls = (typeof node.className === 'string' ? node.className : node.getAttribute('class')) || '';
            const bold = t==='strong'||t==='b'||cls.includes('bold');
            const italic = t==='em'||t==='i'||cls.includes('italic');
            const strike = t==='s'||t==='del'||cls.includes('strike');
            let inner = t === 'code' ? '`'+node.textContent+'`' : getInlineText(node);
            if (strike) inner = '~~'+inner+'~~';
            if (bold && italic) inner = '***'+inner+'***';
            else if (bold) inner = '**'+inner+'**';
            else if (italic) inner = '*'+inner+'*';
            if (t === 'a' && node.href && !node.href.startsWith('javascript')) {
                inner = '['+inner+']('+node.href+')';
            }
            out += inner;
        }
        return out;
    }

    function processBlock(el) {
        const blockType = el.getAttribute('data-block-type') || '';
        if (!CONTENT_TYPES.has(blockType)) return;

        if (blockType === 'file') {
            const nameEl = el.querySelector('.embed-text-container')
                || el.querySelector('[class*="file-name"]') || el;
            const name = nameEl.textContent.trim().split('\\n')[0].trim();
            if (!name || !name.toLowerCase().includes('.pdf') || seenPdf.has(name)) return;
            seenPdf.add(name);
            pdfs.push({ name });
            const safe = name.replace(/[<>:"/\\\\|?*]/g, '_');
            // 用 HTML 注释标记 PDF 占位，便于后续定位
            lines.push('', '[📄 ' + name + '](pdfs/' + safe + ')', '');
            return;
        }

        if (blockType === 'image') {
            const blockId = el.getAttribute('data-block-id') || '';
            if (seenBlockId.has(blockId)) return;

            // 优先使用滚动阶段收集的 src（最可靠）
            let imgData = blockId ? imageMap[blockId] : null;

            // 回退：尝试直接读当前 DOM 中的 img
            if (!imgData) {
                const img = el.querySelector('img');
                if (img) {
                    const src = img.src
                        || img.getAttribute('data-src')
                        || img.getAttribute('data-origin-src') || '';
                    if (src && !src.startsWith('data:') && !src.startsWith('blob:')) {
                        imgData = { src, alt: img.alt || '' };
                    }
                }
            }

            if (!imgData) return;  // 无法获取 src，跳过（会在日志中报告缺失）
            if (blockId) seenBlockId.add(blockId);

            imgCounter++;
            const urlPath = imgData.src.split('?')[0];
            const rawExt = urlPath.split('.').pop() || 'jpg';
            const ext = /^(jpg|jpeg|png|gif|webp|svg)$/i.test(rawExt) ? rawExt.toLowerCase() : 'jpg';
            const filename = 'img_' + String(imgCounter).padStart(3,'0') + '.' + ext;
            images.push({ src: imgData.src, alt: imgData.alt || '', filename, blockId });
            lines.push('', '![' + (imgData.alt || '图片') + '](images/' + filename + ')', '');
            return;
        }

        if (blockType === 'divider') { lines.push('', '---', ''); return; }

        const hm = blockType.match(/^heading(\\d)$/);
        if (hm) {
            const text = el.textContent.trim();
            if (text) lines.push('', '#'.repeat(parseInt(hm[1])) + ' ' + text, '');
            return;
        }

        if (blockType === 'code') {
            const lang = el.getAttribute('data-language')
                || el.querySelector('[data-language]')?.getAttribute('data-language') || '';
            lines.push('', '```' + lang, (el.querySelector('pre,code') || el).textContent, '```', '');
            return;
        }

        if (blockType === 'quote' || blockType === 'callout') {
            const text = el.textContent.trim();
            if (text) {
                lines.push('');
                text.split('\\n').forEach(l => lines.push('> ' + l.trim()));
                lines.push('');
            }
            return;
        }

        if (blockType === 'bullet') {
            const text = getInlineText(el).trim();
            if (text) lines.push('- ' + text);
            return;
        }
        if (blockType === 'ordered') {
            const text = getInlineText(el).trim();
            if (text) lines.push('1. ' + text);
            return;
        }
        if (blockType === 'todo') {
            const checked = !!el.querySelector('[class*="checked"], input:checked');
            const text = getInlineText(el).trim();
            if (text) lines.push((checked ? '- [x] ' : '- [ ] ') + text);
            return;
        }

        if (blockType === 'table') {
            const rows = el.querySelectorAll('tr');
            if (!rows.length) return;
            lines.push('');
            rows.forEach((row, i) => {
                const cells = [...row.querySelectorAll('td,th')]
                    .map(c => c.textContent.trim().replace(/\\|/g,'\\\\|').replace(/\\n/g,' '));
                lines.push('| ' + cells.join(' | ') + ' |');
                if (i === 0) lines.push('| ' + cells.map(()=>'---').join(' | ') + ' |');
            });
            lines.push('');
            return;
        }

        // paragraph / text
        if (blockType === 'paragraph' || blockType === 'text') {
            const text = getInlineText(el).trim();
            if (text) lines.push('', text, '');
        }
    }

    const allBlocks = [...container.querySelectorAll('[data-block-type]')];
    if (allBlocks.length > 0) {
        allBlocks.forEach(processBlock);
    } else {
        // 降级：用标准 HTML 标签
        container.querySelectorAll('h1,h2,h3,h4,h5,h6,p,li,img,pre,blockquote,hr').forEach(el => {
            const t = el.tagName.toLowerCase();
            if (/^h\\d$/.test(t)) {
                lines.push('', '#'.repeat(+t[1]) + ' ' + el.textContent.trim(), '');
            } else if (t === 'p') {
                const text = el.textContent.trim();
                if (text) lines.push('', text, '');
            } else if (t === 'li') {
                lines.push('- ' + el.textContent.trim());
            } else if (t === 'pre') {
                lines.push('', '```', el.textContent, '```', '');
            } else if (t === 'blockquote') {
                lines.push('', '> ' + el.textContent.trim(), '');
            } else if (t === 'hr') {
                lines.push('', '---', '');
            }
        });
    }

    // 清理连续空行
    const finalLines = [];
    let prevEmpty = false;
    for (const line of lines) {
        const empty = line.trim() === '';
        if (empty && prevEmpty) continue;
        finalLines.push(line);
        prevEmpty = empty;
    }

    return { title, markdown: finalLines.join('\\n'), images, pdfs };
}"""


def scroll_and_collect(page, page_url, collect_images=False):
    """滚动页面并在滚动过程中持续收集 PDF（和可选的图片），解决虚拟 DOM 回收问题。
    返回: collect_images=False 时返回 list; True 时返回 (list, dict)
    """
    logger.info("  正在滚动页面加载所有内容...")

    scroll_info = page.evaluate("""() => {
        const container = document.querySelector('[class*="bear-web-x-container"]')
            || document.querySelector('[class*="doc-content"]')
            || document.querySelector('[class*="wiki-content"]');
        if (container) {
            return {
                found: true,
                selector: container.className.split(' ')[0],
                scrollHeight: container.scrollHeight,
                clientHeight: container.clientHeight
            };
        }
        return { found: false };
    }""")

    # 先扫描初始可见区域
    collected = {}
    image_map = {}   # blockId -> {src, alt}
    page_title = page.title()

    def scan_current_view():
        items = page.evaluate(COLLECT_PDF_JS)
        for item in items:
            name = sanitize_filename(item["name"])
            if name not in collected:
                collected[name] = {
                    "name": name,
                    "href": item["href"],
                    "source_page": page_url,
                    "source_title": page_title,
                    "type": "auto",
                }
        if collect_images:
            for img in page.evaluate(COLLECT_IMAGE_JS):
                bid = img.get("blockId", "")
                if bid and bid not in image_map:
                    image_map[bid] = {"src": img["src"], "alt": img.get("alt", "")}

    scan_current_view()

    if not scroll_info["found"]:
        logger.warning("  未找到飞书滚动容器，尝试通用滚动")
        for i in range(50):
            page.mouse.wheel(0, 3000)
            page.wait_for_timeout(300)
            if i % 5 == 4:
                scan_current_view()
        logger.info(f"  滚动完成，累计收集 {len(collected)} 个 PDF, {len(image_map)} 张图片")
        if collect_images:
            return list(collected.values()), image_map
        return list(collected.values())

    selector = scroll_info["selector"]
    view_height = scroll_info["clientHeight"]
    logger.info(f"  容器: {selector}, 总高度: {scroll_info['scrollHeight']}px, 可视: {view_height}px")

    step = int(view_height * 0.8)
    last_scroll_height = 0
    stable_count = 0
    scroll_count = 0
    # 每隔几步扫描一次，捕获当前视口内的 PDF 元素
    SCAN_INTERVAL = 3

    for i in range(500):
        page.evaluate(
            "(args) => { const c = document.querySelector('[class*=\"' + args.sel + '\"]'); if (c) c.scrollTop += args.step; }",
            {"sel": selector, "step": step}
        )
        page.wait_for_timeout(300)
        scroll_count += 1

        if scroll_count % SCAN_INTERVAL == 0:
            scan_current_view()

        if scroll_count % 20 == 0:
            current = page.evaluate(
                "(sel) => { const c = document.querySelector('[class*=\"' + sel + '\"]'); if (!c) return { atBottom: true, scrollHeight: 0 }; return { atBottom: c.scrollTop + c.clientHeight >= c.scrollHeight - 50, scrollHeight: c.scrollHeight, scrollTop: c.scrollTop }; }",
                selector
            )
            logger.info(f"  已滚动 {scroll_count} 步, 位置: {current.get('scrollTop', 0)}/{current.get('scrollHeight', 0)}, 已收集: {len(collected)} 个PDF")

            if current.get("atBottom", False):
                if current["scrollHeight"] == last_scroll_height:
                    stable_count += 1
                    if stable_count >= 2:
                        break
                else:
                    stable_count = 0
                last_scroll_height = current["scrollHeight"]

    # 最后再扫一次底部
    scan_current_view()
    logger.info(f"  滚动完成（共 {scroll_count} 步），累计收集 {len(collected)} 个 PDF, {len(image_map)} 张图片")

    # 滚回顶部
    page.evaluate(
        "(sel) => { const c = document.querySelector('[class*=\"' + sel + '\"]'); if (c) c.scrollTop = 0; }",
        selector
    )
    page.wait_for_timeout(500)

    if collect_images:
        return list(collected.values()), image_map
    return list(collected.values())



# ============================================================
# Step 1: 收集
# ============================================================

def collect_pdf_links(urls: list):
    """从多个页面收集 PDF 链接"""
    from playwright.sync_api import sync_playwright

    all_pdf_links = []

    with sync_playwright() as p:
        browser = connect_browser(p)
        if not browser:
            return

        context = browser.contexts[0]
        page = context.new_page()

        for idx, url in enumerate(urls):
            logger.info(f"\n[页面 {idx+1}/{len(urls)}] {url[:80]}")
            
            try:
                page.goto(url, wait_until="networkidle", timeout=60000)
                page.wait_for_timeout(PAGE_LOAD_WAIT * 1000)
                
                title = page.title()
                logger.info(f"  标题: {title[:60]}")
                
                # 滚动并在过程中持续收集 PDF（解决虚拟DOM回收问题）
                pdfs = scroll_and_collect(page, url)
                logger.info(f"  找到 {len(pdfs)} 个 PDF")
                
                for pdf in pdfs:
                    logger.info(f"    - {pdf['name'][:60]}")
                
                all_pdf_links.extend(pdfs)
                
            except Exception as e:
                logger.error(f"  页面访问失败: {e}")
                continue

        page.close()

    # 去重
    seen = set()
    unique = []
    for link in all_pdf_links:
        if link["name"] not in seen:
            seen.add(link["name"])
            unique.append(link)

    # 合并已有
    if os.path.exists(LINKS_FILE):
        with open(LINKS_FILE, "r", encoding="utf-8") as f:
            existing = json.load(f)
        existing_names = {l["name"] for l in existing}
        for link in unique:
            if link["name"] not in existing_names:
                existing.append(link)
        unique = existing

    with open(LINKS_FILE, "w", encoding="utf-8") as f:
        json.dump(unique, f, ensure_ascii=False, indent=2)

    logger.info(f"\n{'='*50}")
    logger.info(f"收集完成！共 {len(unique)} 个 PDF")
    logger.info(f"保存到: {LINKS_FILE}")
    logger.info(f"下一步: python feishu_pdf_downloader.py download")

    return unique


# ============================================================
# Step 2: 下载
# ============================================================


# ============================================================
# Step 3: 导出 Markdown（含图片 + PDF）
# ============================================================

def download_page_images(page, images, images_dir):
    """用浏览器已登录的 session 下载图片，带重试"""
    ok_count = 0
    fail_count = 0
    for img_info in images:
        out_path = os.path.join(images_dir, img_info["filename"])
        if os.path.exists(out_path) and os.path.getsize(out_path) > 100:
            ok_count += 1
            continue
        src = img_info["src"]
        success = False
        for attempt in range(3):
            try:
                resp = page.request.get(src, timeout=30000)
                if resp.ok:
                    data = resp.body()
                    if len(data) > 100:
                        with open(out_path, "wb") as f:
                            f.write(data)
                        logger.info(f"    ✓ {img_info['filename']} ({len(data)//1024} KB)")
                        ok_count += 1
                        success = True
                        break
                    else:
                        logger.warning(f"    图片响应为空 ({attempt+1}/3): {src[:70]}")
                else:
                    logger.warning(f"    图片 HTTP {resp.status} ({attempt+1}/3): {src[:70]}")
            except Exception as e:
                logger.warning(f"    图片异常 ({attempt+1}/3): {e} — {src[:60]}")
            if attempt < 2:
                page.wait_for_timeout(1000)
        if not success:
            fail_count += 1
            logger.error(f"    ✗ 图片失败: {img_info['filename']} — {src[:70]}")
    logger.info(f"    图片: 成功 {ok_count}, 失败 {fail_count} / 共 {len(images)}")


def export_single_page(page, url, output_dir):
    """导出单个页面为 Markdown + 图片（PDF 仅建占位目录，由 download 命令填充）"""
    logger.info(f"  导航到页面...")
    page.goto(url, wait_until="networkidle", timeout=60000)
    page.wait_for_timeout(PAGE_LOAD_WAIT * 1000)

    # 滚动全程收集 PDF 列表 + 图片 blockId→src 映射
    _, image_map = scroll_and_collect(page, url, collect_images=True)
    logger.info(f"  滚动收集到 {len(image_map)} 张图片 src")
    page.wait_for_timeout(500)

    # 提取内容（传入 image_map，解决虚拟 DOM 图片丢失问题）
    data = page.evaluate(EXTRACT_CONTENT_JS, image_map)
    title = sanitize_filename(data["title"]) or "Untitled"
    logger.info(f"  标题: {title}")
    logger.info(f"  提取图片: {len(data['images'])} 张, PDF 占位: {len(data['pdfs'])} 个")

    # 建立目录结构
    page_dir = os.path.join(output_dir, title)
    images_dir = os.path.join(page_dir, "images")
    pdfs_dir = os.path.join(page_dir, "pdfs")
    os.makedirs(images_dir, exist_ok=True)
    os.makedirs(pdfs_dir, exist_ok=True)  # 占位目录，download 命令填充 PDF

    # 下载图片
    if data["images"]:
        logger.info(f"  下载图片...")
        download_page_images(page, data["images"], images_dir)
    else:
        logger.info(f"  无图片需要下载")

    # 写 Markdown 文件（PDF 链接已作为占位符嵌入 markdown）
    md_path = os.path.join(page_dir, title + ".md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(f"# {data['title']}\n\n")
        f.write(f"> 来源: {url}\n\n")
        f.write("---\n\n")
        f.write(data["markdown"].strip())
        f.write("\n")

    logger.info(f"  ✓ Markdown 已保存: {md_path}")
    logger.info(f"  ℹ PDF 占位目录: {pdfs_dir}（运行 download 命令后自动填充）")
    return page_dir  # 返回页面目录供 batch_download 定位


def export_pages(urls, output_dir):
    """批量导出多个页面为 Markdown"""
    from playwright.sync_api import sync_playwright

    os.makedirs(output_dir, exist_ok=True)
    logger.info(f"共 {len(urls)} 个页面待导出，输出目录: {output_dir}")

    with sync_playwright() as p:
        browser = connect_browser(p)
        if not browser:
            return

        context = browser.contexts[0]
        page = context.new_page()

        success_count = 0
        for idx, url in enumerate(urls):
            logger.info(f"\n[{idx+1}/{len(urls)}] {url[:80]}")
            try:
                export_single_page(page, url, output_dir)
                success_count += 1
            except Exception as e:
                logger.error(f"  导出失败: {e}")
                import traceback
                logger.debug(traceback.format_exc())

        page.close()

    logger.info(f"\n{'='*50}")
    logger.info(f"导出完成！成功 {success_count}/{len(urls)} 个页面")
    logger.info(f"文件保存在: {output_dir}/")

def get_page_folder(pdf_info: dict) -> str:
    """根据来源页面标题生成子文件夹名"""
    raw_title = pdf_info.get("source_title", "")
    title = clean_page_title(raw_title)
    if not title:
        # 用 URL 最后一段作为兜底
        title = pdf_info.get("source_page", "unknown").rstrip("/").split("/")[-1]
    return sanitize_filename(title) or "unknown"


def _save_progress(progress_file: str, completed: set):
    """原子写入进度文件（先写 .tmp 再 replace，防止崩溃时损坏）"""
    tmp = progress_file + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(list(completed), f, ensure_ascii=False)
        os.replace(tmp, progress_file)
    except Exception as e:
        logger.warning(f"进度文件写入失败: {e}")
        try:
            os.remove(tmp)
        except Exception:
            pass


def batch_download():
    """批量下载 PDF，按源页面分组，每页只导航一次"""
    from playwright.sync_api import sync_playwright
    from collections import defaultdict

    if not os.path.exists(LINKS_FILE):
        logger.error(f"未找到: {LINKS_FILE}")
        return

    with open(LINKS_FILE, "r", encoding="utf-8") as f:
        pdf_links = json.load(f)

    # 按源页面 URL 分组（保持原始顺序）
    groups = defaultdict(list)
    for item in pdf_links:
        groups[item["source_page"]].append(item)

    total_pdfs = len(pdf_links)
    logger.info(f"共 {total_pdfs} 个 PDF，分布在 {len(groups)} 个页面:")
    for src_url, items in groups.items():
        folder = get_page_folder(items[0])
        logger.info(f"  📁 {folder}/ ({len(items)} 个)")

    os.makedirs(OUTPUT_DIR, exist_ok=True)

    # 断点续传：先读进度文件，再用磁盘文件校正（防止进度文件损坏丢失）
    progress_file = os.path.join(OUTPUT_DIR, "_progress.json")
    completed = set()
    if os.path.exists(progress_file):
        try:
            with open(progress_file, "r", encoding="utf-8") as f:
                completed = set(json.load(f))
            logger.info(f"进度文件: {len(completed)} 条记录")
        except (json.JSONDecodeError, UnicodeDecodeError, Exception) as e:
            logger.warning(f"进度文件损坏，将从磁盘重建: {e}")

    # 扫描磁盘已存在文件，补全 completed（进度文件损坏/丢失时也能正确跳过）
    disk_count = 0
    for src_url, items in groups.items():
        folder = get_page_folder(items[0])
        folder_dir = os.path.join(OUTPUT_DIR, folder)
        for pdf_info in items:
            name = pdf_info["name"]
            fname = name if name.lower().endswith(".pdf") else name + ".pdf"
            fpath = os.path.join(folder_dir, sanitize_filename(fname))
            key = f"{folder}/{name}"
            if key not in completed and os.path.exists(fpath) and os.path.getsize(fpath) > 1024:
                completed.add(key)
                disk_count += 1
    if disk_count:
        logger.info(f"磁盘扫描补全 {disk_count} 条，共跳过 {len(completed)} 个")
        # 将重建后的进度写回文件
        _save_progress(progress_file, completed)
    elif completed:
        logger.info(f"已完成 {len(completed)} 个，跳过")

    with sync_playwright() as p:
        browser = connect_browser(p)
        if not browser:
            return

        context = browser.contexts[0]
        page = context.new_page()

        success_count = 0
        fail_count = 0
        fail_list = []
        global_idx = 0

        for source_url, items in groups.items():
            folder = get_page_folder(items[0])
            # 优先填充 export 结构的 pdfs/ 子目录，否则存到独立的 feishu_pdfs/
            export_pdfs_dir = os.path.join(EXPORT_DIR, folder, "pdfs")
            if os.path.isdir(os.path.join(EXPORT_DIR, folder)):
                output_dir = export_pdfs_dir
                logger.info(f"  → 检测到 export 目录，PDF 将写入: {export_pdfs_dir}")
            else:
                output_dir = os.path.join(OUTPUT_DIR, folder)
            os.makedirs(output_dir, exist_ok=True)

            # 检查本页是否全部已完成
            pending = [i for i in items
                       if f"{folder}/{i['name']}" not in completed]
            if not pending:
                global_idx += len(items)
                logger.info(f"\n📁 {folder}/ — 全部已完成，跳过")
                continue

            # 每个源页面只导航一次
            logger.info(f"\n📁 {folder}/ — 导航到页面...")
            try:
                page.goto(source_url, wait_until="networkidle", timeout=60000)
                page.wait_for_timeout(PAGE_LOAD_WAIT * 1000)
            except Exception as e:
                logger.error(f"  页面导航失败: {e}")
                global_idx += len(items)
                continue

            for pdf_info in items:
                global_idx += 1
                name = pdf_info["name"]
                progress_key = f"{folder}/{name}"

                if progress_key in completed:
                    logger.info(f"[{global_idx}/{total_pdfs}] 跳过: {name[:55]}")
                    continue

                logger.info(f"[{global_idx}/{total_pdfs}] {name[:60]}")

                success = False
                for attempt in range(MAX_RETRIES):
                    try:
                        # 不再在 download_single_pdf 里导航，直接传已在当前页的标记
                        success = _download_pdf_on_current_page(page, name, output_dir)
                        if success:
                            break
                        logger.warning(f"  第 {attempt+1} 次未成功")
                    except Exception as e:
                        logger.warning(f"  第 {attempt+1} 次异常: {e}")
                    page.wait_for_timeout(1500)

                if success:
                    success_count += 1
                    completed.add(progress_key)
                    _save_progress(progress_file, completed)
                else:
                    fail_count += 1
                    fail_list.append({"name": name, "folder": folder,
                                       "source": source_url})
                    logger.error(f"  ✗ 失败: {name[:55]}")

                page.wait_for_timeout(DOWNLOAD_INTERVAL * 1000)

        page.close()

    if fail_list:
        with open("failed_pdfs.json", "w", encoding="utf-8") as f:
            json.dump(fail_list, f, ensure_ascii=False, indent=2)

    logger.info(f"\n{'='*50}")
    logger.info(f"下载完成！成功: {success_count}, 失败: {fail_count}")
    logger.info(f"文件保存在: {OUTPUT_DIR}/")
    if fail_list:
        logger.info(f"失败列表: failed_pdfs.json")


EXTRACT_PDF_JS = """() => new Promise((resolve, reject) => {
    if (!window.PDFViewerApplication || !window.PDFViewerApplication.pdfDocument) {
        reject('not ready'); return;
    }
    window.PDFViewerApplication.pdfDocument.getData()
        .then(data => {
            const bytes = new Uint8Array(data);
            let bin = '';
            const chunk = 8192;
            for (let i = 0; i < bytes.length; i += chunk)
                bin += String.fromCharCode.apply(null, bytes.subarray(i, Math.min(i+chunk, bytes.length)));
            resolve(btoa(bin));
        })
        .catch(e => reject(e.toString()));
})"""

PDF_READY_CHECK = "() => !!(window.PDFViewerApplication && window.PDFViewerApplication.pdfDocument)"


def _download_pdf_on_current_page(page, pdf_name: str, output_dir: str) -> bool:
    """在已加载的页面上点击并提取单个 PDF（含详细计时日志）"""
    if not pdf_name.lower().endswith(".pdf"):
        pdf_name = pdf_name + ".pdf"

    output_path = os.path.join(output_dir, sanitize_filename(pdf_name))
    if os.path.exists(output_path) and os.path.getsize(output_path) > 1024:
        logger.info(f"  已存在，跳过")
        return True

    t0 = time.time()

    def elapsed():
        return f"T+{time.time()-t0:.1f}s"

    # 记录点击前的状态（用于后续检测「新出现」的 frame/page）
    context = page.context
    pages_before = set(id(p) for p in context.pages)
    frames_before = {f.url for f in page.frames if f.url}

    # 点击附件：先用普通 locator，失败则滚动查找
    clicked = click_pdf_attachment(page, pdf_name)
    if not clicked:
        base = pdf_name.replace(".pdf", "").strip()
        logger.info(f"  元素不在当前DOM，滚动查找: {base[:45]}...")
        clicked = scroll_until_found(page, base)
    if not clicked:
        logger.warning(f"  无法找到: {pdf_name[:50]}")
        return False

    logger.info(f"  [{elapsed()}] 点击完成，等待预览...")

    # ── 等待预览出现（两种模式：iframe 嵌入 或 新标签页） ──
    target_frame = None
    preview_page = None
    deadline = time.time() + PREVIEW_TIMEOUT / 1000

    while time.time() < deadline:
        # 模式1：新标签页
        for p in context.pages:
            if id(p) not in pages_before:
                preview_page = p
                logger.info(f"  [{elapsed()}] 检测到新标签页: {p.url[:70]}")
                break
        if preview_page:
            break

        # 模式2：新 iframe（URL 不在点击前的集合里）
        for frame in page.frames:
            url = frame.url or ""
            if ("internal-api-drive-stream" in url or "preview_tpl" in (frame.name or "")) \
                    and url not in frames_before:
                target_frame = frame
                logger.info(f"  [{elapsed()}] 检测到新iframe: {url[:70]}")
                break
        if target_frame:
            break

        page.wait_for_timeout(150)

    # 回退：如果没检测到「新」的，找任意已有的预览 frame
    if not target_frame and not preview_page:
        for frame in page.frames:
            url = frame.url or ""
            if "internal-api-drive-stream" in url or "preview_tpl" in (frame.name or ""):
                target_frame = frame
                logger.info(f"  [{elapsed()}] 使用现有iframe（回退）: {url[:70]}")
                break

    if not target_frame and not preview_page:
        logger.warning(f"  [{elapsed()}] 未找到预览（frames={len(page.frames)}, pages={len(context.pages)}）")
        close_preview(page)
        return False

    # 选定要操作的 frame
    working_frame = preview_page.main_frame if preview_page else target_frame

    # ── 等待 PDFViewerApplication 就绪 ──
    logger.info(f"  [{elapsed()}] 等待 PDF 查看器就绪...")
    raw = None
    try:
        working_frame.wait_for_function(PDF_READY_CHECK, timeout=PDF_READY_TIMEOUT)
        logger.info(f"  [{elapsed()}] 查看器就绪")

        # 优先：通过 URL 直接 HTTP 下载（绕过 CDP base64 序列化瓶颈）
        pdf_url = working_frame.evaluate("""() => {
            const app = window.PDFViewerApplication;
            return app?.url
                || app?.pdfDocument?.loadingTask?.url
                || app?.pdfLoadingTask?.url
                || null;
        }""")

        if pdf_url:
            logger.info(f"  [{elapsed()}] 直接下载: {pdf_url[:70]}")
            try:
                resp = page.request.get(pdf_url, timeout=60000)
                if resp.ok:
                    raw = resp.body()
                    logger.info(f"  [{elapsed()}] HTTP下载完成 ({len(raw)/1024:.1f} KB)")
                else:
                    logger.warning(f"  [{elapsed()}] HTTP失败 {resp.status}，回退getData")
            except Exception as e:
                logger.warning(f"  [{elapsed()}] HTTP异常: {e}，回退getData")

        # 回退：getData() base64（慢，但保底）
        if raw is None:
            logger.info(f"  [{elapsed()}] 使用getData()提取...")
            pdf_data = working_frame.evaluate(EXTRACT_PDF_JS)
            raw = base64.b64decode(pdf_data)
            logger.info(f"  [{elapsed()}] getData完成 ({len(raw)/1024:.1f} KB)")

    except Exception as e:
        logger.warning(f"  [{elapsed()}] 提取失败: {e}")

    # 关闭预览
    logger.info(f"  [{elapsed()}] 关闭预览...")
    if preview_page:
        try:
            preview_page.close()
        except Exception:
            pass
    else:
        close_preview(page)
    logger.info(f"  [{elapsed()}] 预览已关闭")

    if not raw:
        return False

    with open(output_path, "wb") as f:
        f.write(raw)
    logger.info(f"  ✓ {pdf_name[:55]} ({len(raw)/1024:.1f} KB)")
    return True


def download_single_pdf(page, pdf_info: dict, output_dir: str) -> bool:
    """下载单个 PDF 到指定目录"""
    name = pdf_info["name"]
    source_page = pdf_info["source_page"]

    if not name.lower().endswith(".pdf"):
        name = name + ".pdf"

    os.makedirs(output_dir, exist_ok=True)
    output_path = os.path.join(output_dir, sanitize_filename(name))

    if os.path.exists(output_path) and os.path.getsize(output_path) > 1024:
        logger.info(f"  已存在，跳过")
        return True

    # 1. 导航到源页面（已在当前页则跳过）
    current_url = page.url.split('?')[0]
    target_url = source_page.split('?')[0]
    if current_url != target_url:
        page.goto(source_page, wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(PAGE_LOAD_WAIT * 1000)

    # 2. 点击 PDF 附件打开预览
    clicked = click_pdf_attachment(page, name)
    if not clicked:
        logger.warning(f"  无法找到: {name[:50]}")
        return False

    # 3. 轮询等待预览 iframe 出现（替代固定 sleep）
    frame = wait_for_preview_frame(page, PREVIEW_TIMEOUT)
    if not frame:
        logger.warning(f"  预览 iframe 未出现")
        close_preview(page)
        return False

    # 4. 等待 PDFViewerApplication 就绪并提取数据
    extract_js = """() => {
        return new Promise((resolve, reject) => {
            if (!window.PDFViewerApplication || !window.PDFViewerApplication.pdfDocument) {
                reject('not ready');
                return;
            }
            window.PDFViewerApplication.pdfDocument.getData()
                .then(data => {
                    const bytes = new Uint8Array(data);
                    let binary = '';
                    const chunk = 8192;
                    for (let i = 0; i < bytes.length; i += chunk) {
                        binary += String.fromCharCode.apply(null, bytes.subarray(i, Math.min(i+chunk, bytes.length)));
                    }
                    resolve(btoa(binary));
                })
                .catch(err => reject(err.toString()));
        });
    }"""

    pdf_data = None
    try:
        frame.wait_for_function(
            "() => !!(window.PDFViewerApplication && window.PDFViewerApplication.pdfDocument)",
            timeout=PDF_READY_TIMEOUT
        )
        pdf_data = frame.evaluate(extract_js)
    except Exception as e:
        logger.warning(f"  提取失败: {e}")

    if not pdf_data:
        close_preview(page)
        return False

    # 5. 保存
    raw_data = base64.b64decode(pdf_data)
    with open(output_path, "wb") as f:
        f.write(raw_data)

    logger.info(f"  ✓ {name[:55]} ({len(raw_data)/1024:.1f} KB)")
    close_preview(page)
    return True


def scroll_until_found(page, base_name: str, max_scroll_ms: int = 30000) -> bool:
    """
    飞书使用虚拟 DOM，元素不在视口时不存在于 DOM 中。
    此函数向下滚动，每步检查目标元素是否出现，出现即点击。
    """
    step = 600  # px，约 80% 视口高度
    deadline = time.time() + max_scroll_ms / 1000

    while time.time() < deadline:
        # 检查是否出现了
        for selector in ["span.embed-inline-link.file-block", "[data-block-type='file']"]:
            try:
                loc = page.locator(selector).filter(has_text=base_name)
                if loc.count() > 0:
                    loc.first.scroll_into_view_if_needed(timeout=3000)
                    page.wait_for_timeout(300)
                    loc.first.click(timeout=3000)
                    logger.info(f"  点击方式: scroll+locator({selector})")
                    return True
            except Exception:
                continue

        # 还没找到，继续向下滚动
        at_bottom = page.evaluate("""() => {
            const c = document.querySelector('[class*="bear-web-x-container"]');
            if (!c) return true;
            c.scrollTop += """ + str(step) + """;
            return c.scrollTop + c.clientHeight >= c.scrollHeight - 50;
        }""")
        page.wait_for_timeout(250)

        if at_bottom:
            # 已到底，最后再扫一次
            for selector in ["span.embed-inline-link.file-block", "[data-block-type='file']"]:
                try:
                    loc = page.locator(selector).filter(has_text=base_name)
                    if loc.count() > 0:
                        loc.first.scroll_into_view_if_needed(timeout=3000)
                        page.wait_for_timeout(300)
                        loc.first.click(timeout=3000)
                        logger.info(f"  点击方式: scroll+locator({selector})[底部]")
                        return True
                except Exception:
                    continue
            break  # 到底也没找到

    return False


def click_pdf_attachment(page, pdf_name: str) -> bool:
    """
    点击 PDF 附件打开预览。
    使用 Playwright locator API 自动滚动到元素并点击，解决 block-hidden 问题。
    """
    base_name = pdf_name.replace(".pdf", "").strip()

    # 策略1: span.embed-inline-link.file-block 是真正可点击的容器
    for selector in [
        "span.embed-inline-link.file-block",
        "[data-block-type='file']",
    ]:
        try:
            loc = page.locator(selector).filter(has_text=base_name)
            count = loc.count()
            if count > 0:
                loc.first.scroll_into_view_if_needed(timeout=5000)
                page.wait_for_timeout(500)
                loc.first.click(timeout=5000)
                logger.info(f"  点击方式: locator({selector})")
                return True
        except Exception as e:
            logger.debug(f"  locator {selector} 失败: {e}")
            continue

    # 策略2: 通过 data-block-id 定位再找内部可点击子元素
    try:
        clicked = page.evaluate("""(baseName) => {
            const clean = baseName.replace(/\\s+/g, '').replace(/[（()）【】]/g, '');
            const blocks = document.querySelectorAll('[data-block-type="file"]');
            for (const block of blocks) {
                const t = block.textContent.replace(/\\s+/g, '').replace(/[（()）【】]/g, '');
                if (t.includes(clean)) {
                    const inner = block.querySelector('.embed-inline-link') || block;
                    inner.click();
                    return 'js-block';
                }
            }
            return null;
        }""", base_name)
        if clicked:
            logger.info(f"  点击方式: {clicked}")
            return True
    except Exception as e:
        logger.debug(f"  js-block 策略失败: {e}")

    return False


def close_preview(page):
    """关闭 PDF 预览（用 JS click 避免 Playwright 等待导航）"""
    try:
        close_btn = page.query_selector('[class*="close"], [aria-label="关闭"], [aria-label="Close"]')
        if close_btn:
            # 用 JS click 而非 Playwright click，避免触发导航等待
            page.evaluate("el => el.click()", close_btn)
        else:
            page.keyboard.press("Escape")
    except Exception:
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
    page.wait_for_timeout(500)


def extract_pdf_from_frames(page) -> str:
    """从 frames 中提取 PDF 数据"""
    extract_js = """() => {
        return new Promise((resolve, reject) => {
            try {
                if (!window.PDFViewerApplication || 
                    !window.PDFViewerApplication.pdfDocument) {
                    reject('not ready');
                    return;
                }
                window.PDFViewerApplication.pdfDocument.getData()
                    .then(data => {
                        const bytes = new Uint8Array(data);
                        let binary = '';
                        const chunkSize = 8192;
                        for (let i = 0; i < bytes.length; i += chunkSize) {
                            const chunk = bytes.subarray(i, Math.min(i + chunkSize, bytes.length));
                            binary += String.fromCharCode.apply(null, chunk);
                        }
                        resolve(btoa(binary));
                    })
                    .catch(err => reject(err.toString()));
            } catch(e) {
                reject(e.toString());
            }
        });
    }"""

    # 先搜索已知的预览 frame
    for frame in page.frames:
        url = frame.url or ""
        name = frame.name or ""
        if ("internal-api-drive-stream" in url or "preview_tpl" in name):
            try:
                frame.wait_for_function(
                    "() => !!(window.PDFViewerApplication && window.PDFViewerApplication.pdfDocument)",
                    timeout=20000
                )
                data = frame.evaluate(extract_js)
                if data:
                    logger.info(f"  找到预览 frame: {name or url[:50]}")
                    return data
            except:
                continue

    # 暴力搜索
    logger.info("  暴力搜索 frames...")
    for frame in page.frames:
        try:
            has = frame.evaluate(
                "() => !!(window.PDFViewerApplication && window.PDFViewerApplication.pdfDocument)"
            )
            if has:
                data = frame.evaluate(extract_js)
                if data:
                    return data
        except:
            continue

    return None


def sanitize_filename(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*]', '_', name)
    name = re.sub(r'[\x00-\x1f]', '', name)
    name = name.strip('. ')
    if len(name) > 200:
        base, ext = os.path.splitext(name)
        name = base[:195] + ext
    return name


# ============================================================
# 主入口
# ============================================================

def main():
    parser = argparse.ArgumentParser(
        description="飞书知识库 PDF 批量导出工具 v3",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
使用示例：

  # 收集单个页面的 PDF
  python feishu_pdf_downloader.py collect --urls "https://xxx.feishu.cn/wiki/aaa"

  # 收集多个页面（逗号分隔）
  python feishu_pdf_downloader.py collect --urls "https://xxx/wiki/aaa,https://xxx/wiki/bbb,https://xxx/wiki/ccc"

  # 从文件读取 URL 列表（每行一个URL）
  python feishu_pdf_downloader.py collect --url-file urls.txt

  # 下载已收集的 PDF
  python feishu_pdf_downloader.py download
  
  # 清除进度重新下载
  python feishu_pdf_downloader.py download --reset

  # 导出为 Markdown（含图片+PDF，推荐）
  python feishu_pdf_downloader.py export --url-file urls.txt

  # 导出单个页面
  python feishu_pdf_downloader.py export --urls "https://xxx.feishu.cn/wiki/aaa"
        """
    )

    subparsers = parser.add_subparsers(dest="command")

    collect_p = subparsers.add_parser("collect", help="收集 PDF 链接")
    collect_p.add_argument("--urls", help="页面URL，多个用逗号分隔")
    collect_p.add_argument("--url-file", help="URL列表文件（每行一个）")

    download_p = subparsers.add_parser("download", help="批量下载")
    download_p.add_argument("--reset", action="store_true", help="清除进度重新下载")

    all_p = subparsers.add_parser("all", help="收集+下载")
    all_p.add_argument("--urls", help="页面URL，多个用逗号分隔")
    all_p.add_argument("--url-file", help="URL列表文件")

    export_p = subparsers.add_parser("export", help="导出为 Markdown（含图片和PDF）")
    export_p.add_argument("--urls", help="页面URL，多个用逗号分隔")
    export_p.add_argument("--url-file", help="URL列表文件（每行一个）")
    export_p.add_argument("--output-dir", default=EXPORT_DIR,
                          help=f"输出目录（默认: {EXPORT_DIR}）")

    args = parser.parse_args()

    if args.command == "export":
        urls = []
        if hasattr(args, 'urls') and args.urls:
            urls = [u.strip() for u in args.urls.split(",") if u.strip()]
        if hasattr(args, 'url_file') and args.url_file:
            with open(args.url_file, "r") as f:
                urls.extend([line.strip() for line in f if line.strip()])
        if not urls:
            logger.error("请提供URL: --urls 或 --url-file")
            return
        export_pages(urls, args.output_dir)
        return

    if args.command in ("collect", "all"):
        urls = []
        if hasattr(args, 'urls') and args.urls:
            urls = [u.strip() for u in args.urls.split(",") if u.strip()]
        if hasattr(args, 'url_file') and args.url_file:
            with open(args.url_file, "r") as f:
                urls.extend([line.strip() for line in f if line.strip()])
        
        if not urls:
            logger.error("请提供URL: --urls 或 --url-file")
            return
        
        logger.info(f"共 {len(urls)} 个页面待扫描")
        links = collect_pdf_links(urls)
        
        if args.command == "all" and links:
            batch_download()

    elif args.command == "download":
        if hasattr(args, 'reset') and args.reset:
            progress_file = os.path.join(OUTPUT_DIR, "_progress.json")
            if os.path.exists(progress_file):
                os.remove(progress_file)
                logger.info("已清除下载进度")
        batch_download()
    else:
        parser.print_help()


if __name__ == "__main__":
    main()