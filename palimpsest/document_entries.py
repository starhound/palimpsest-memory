"""Shared deterministic paragraph splitter for durable memory documents."""
import re


def split_document_content(content):
    normalized = re.sub(r'\n\s*\u00a7\s*\n', '\n\n', content)
    normalized = re.sub(r'\n\s*\u00a7\s*', '\n\n', normalized)
    parts = re.split(r'\n\n+', normalized)
    entries = []
    for part in parts:
        paragraph = part.strip()
        if paragraph and paragraph != '\u00a7':
            paragraph = re.sub(r'^\u00a7\s*|\s*\u00a7$', '', paragraph).strip()
            if paragraph:
                entries.append(paragraph)
    return entries