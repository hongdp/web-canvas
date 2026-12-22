"""Port of src/utils/diffResolution.ts — the string half only.

`collectDiffRanges` walks ProseMirror nodes in the editor and stays there.
"""
import re


def resolve_diff_markup_in_html(html: str, action: str) -> str:
    """resolveDiffMarkupInHtml: action 'accept' | 'reject'."""
    removed = "ins" if action == "reject" else "del"
    kept = "del" if action == "reject" else "ins"
    # Table rows go as rows: the discarded ones whole, the kept ones unmarked,
    # and a table left without rows with them.
    discarded_row = "insert" if action == "reject" else "delete"
    html = re.sub(rf'<tr\b[^>]*\bdata-diff-row="{discarded_row}"[^>]*>[\s\S]*?</tr\s*>', "", html, flags=re.I)
    html = re.sub(r'<tr\b[^>]*\bdata-diff-row="[^"]*"[^>]*>',
                  lambda m: re.sub(r'\s+data-diff-(?:row|id)="[^"]*"', "", m.group(0), flags=re.I), html, flags=re.I)
    html = re.sub(r'<table\b[^>]*>\s*(?:<tbody\b[^>]*>\s*</tbody>\s*)?</table\s*>', "", html, flags=re.I)
    body = rf"(?:(?!</{removed}\b)[\s\S])*"
    emptied_block = re.compile(
        rf'<(p|h[1-6]|li|blockquote)\b[^>]*>\s*(?:<{removed}[^>]*data-diff-id="[^"]*"[^>]*>{body}</{removed}>\s*)+</\1>', re.I)
    stripped = emptied_block.sub("", html)
    if stripped != html:
        previous = None
        while previous != stripped:
            previous = stripped
            stripped = re.sub(r"<(li|ul|ol|blockquote)\b[^>]*>\s*</\1>", "", stripped, flags=re.I)
    stripped = re.sub(rf'<{removed}[^>]*data-diff-id="[^"]*"[^>]*>[\s\S]*?</{removed}>', "", stripped, flags=re.I)
    return re.sub(rf'<{kept}[^>]*data-diff-id="[^"]*"[^>]*>([\s\S]*?)</{kept}>', r"\1", stripped, flags=re.I)
