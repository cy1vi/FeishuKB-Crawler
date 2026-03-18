"""
手动收集 PDF 链接的辅助脚本
=============================
如果自动收集目录树效果不好（飞书的DOM结构可能变化），
你可以用这个脚本：在浏览器Console中运行JS收集链接，
然后粘贴到这里处理。

使用方式：
  1. 在飞书知识库的每个目录页面中，打开Console执行下面的JS代码
  2. 把输出的JSON复制保存
  3. 运行本脚本合并所有收集结果
"""

import json
import os

# ============================================================
# 在飞书页面的 Console 中执行这段 JS 来收集当前页面的 PDF 链接：
# ============================================================

CONSOLE_JS_CODE = """
// ===== 复制这段代码到飞书页面的Console中执行 =====
(() => {
    const results = [];
    const pageUrl = window.location.href;
    const pageTitle = document.title;
    
    // 查找所有包含 .pdf 的元素
    const walker = document.createTreeWalker(
        document.body,
        NodeFilter.SHOW_TEXT,
        null,
        false
    );
    
    const pdfElements = new Set();
    while (walker.nextNode()) {
        if (walker.currentNode.textContent.includes('.pdf')) {
            // 找到最近的可点击父元素
            let el = walker.currentNode.parentElement;
            while (el && el.tagName !== 'A' && !el.onclick) {
                el = el.parentElement;
            }
            if (el) pdfElements.add(el);
        }
    }
    
    // 也查找所有链接
    document.querySelectorAll('a').forEach(a => {
        const text = a.textContent.trim();
        if (text.toLowerCase().includes('.pdf')) {
            pdfElements.add(a);
        }
    });
    
    pdfElements.forEach(el => {
        const text = el.textContent.trim().split('\\n')[0].trim();
        if (text.includes('.pdf')) {
            results.push({
                name: text,
                href: el.href || '',
                source_page: pageUrl,
                source_title: pageTitle,
                type: 'manual'
            });
        }
    });
    
    // 去重并输出
    const unique = [...new Map(results.map(r => [r.name, r])).values()];
    
    console.log(`找到 ${unique.length} 个 PDF 文件:`);
    unique.forEach(r => console.log(`  - ${r.name}`));
    
    // 复制到剪贴板
    const jsonStr = JSON.stringify(unique, null, 2);
    copy(jsonStr);
    console.log('\\n结果已复制到剪贴板！请粘贴保存。');
    
    return unique;
})();
// ===== JS代码结束 =====
"""


def merge_collected_links():
    """合并多次收集的 PDF 链接"""
    
    print("=" * 50)
    print("PDF 链接合并工具")
    print("=" * 50)
    print()
    print("请将从Console复制的JSON内容粘贴到下面")
    print("每次粘贴一个页面的结果，粘贴完成后输入空行")
    print("所有页面都粘贴完后，输入 'done' 结束")
    print()
    
    all_links = []
    batch_count = 0
    
    while True:
        print(f"--- 第 {batch_count + 1} 批（输入 'done' 结束）---")
        lines = []
        while True:
            try:
                line = input()
            except EOFError:
                break
            if line.strip().lower() == 'done':
                break
            if line.strip() == '' and lines:
                break
            lines.append(line)
        
        if not lines or lines[0].strip().lower() == 'done':
            break
        
        text = '\n'.join(lines)
        try:
            data = json.loads(text)
            if isinstance(data, list):
                all_links.extend(data)
                batch_count += 1
                print(f"  ✓ 已添加 {len(data)} 个链接\n")
            else:
                print("  ✗ 格式错误，需要JSON数组\n")
        except json.JSONDecodeError as e:
            print(f"  ✗ JSON解析失败: {e}\n")
    
    # 去重
    seen = set()
    unique = []
    for link in all_links:
        key = link.get('name', '')
        if key and key not in seen:
            seen.add(key)
            unique.append(link)
    
    # 保存
    output_file = "pdf_links.json"
    with open(output_file, 'w', encoding='utf-8') as f:
        json.dump(unique, f, ensure_ascii=False, indent=2)
    
    print(f"\n{'=' * 50}")
    print(f"合并完成！共 {len(unique)} 个唯一 PDF 链接")
    print(f"已保存到: {output_file}")
    print(f"现在可以运行: python feishu_pdf_downloader.py download")


# 也可以直接从文件合并
def merge_from_files():
    """从多个JSON文件合并"""
    import glob
    
    files = glob.glob("collected_*.json")
    if not files:
        print("未找到 collected_*.json 文件")
        return
    
    all_links = []
    for f in files:
        with open(f, 'r', encoding='utf-8') as fp:
            data = json.load(fp)
            all_links.extend(data)
            print(f"从 {f} 加载了 {len(data)} 个链接")
    
    seen = set()
    unique = []
    for link in all_links:
        key = link.get('name', '')
        if key and key not in seen:
            seen.add(key)
            unique.append(link)
    
    with open("pdf_links.json", 'w', encoding='utf-8') as f:
        json.dump(unique, f, ensure_ascii=False, indent=2)
    
    print(f"\n合并完成: {len(unique)} 个唯一链接 -> pdf_links.json")


if __name__ == "__main__":
    print("\n在飞书页面Console中执行以下JS代码来收集PDF链接：")
    print("-" * 50)
    print(CONSOLE_JS_CODE)
    print("-" * 50)
    print()
    
    merge_collected_links()
