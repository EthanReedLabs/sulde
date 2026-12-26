"""Draft boundary tests; synthetic inputs, no production state or model calls."""
from __future__ import annotations

import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
AUTO = runpy.run_path(str(ROOT / "scripts/kb/auto-sediment.py"))


def document(related):
    return "---\ndoc_id: ap-0028\n" + related + "\nsummary: unchanged\n---\n\n# Body\n\nKeep body.\n"


class DraftSyntaxTests(unittest.TestCase):
    def test_inline_normal_control_is_unchanged(self):
        text = document('related: [ap-0001, "tech-docs/边界"]')
        fields, body = AUTO['split_frontmatter'](text)
        self.assertEqual(fields['related'], '[ap-0001, "tech-docs/边界"]')
        self.assertEqual(AUTO['related_ids'](text), ['ap-0001', 'tech-docs/边界'])
        self.assertEqual(body, '# Body\n\nKeep body.')
        self.assertEqual(AUTO['reverse_link_text'](text, 'ap-0001'), text)

    def test_block_related_preserves_order_strings_and_body(self):
        for indent in ('', '  ', '    '):
            with self.subTest(indent=indent):
                text = document(f'related:\n{indent}- ap-0001\n# annotation\n{indent}- "tech-docs/边界"\n{indent}- \'ap-0002\'')
                fields, body = AUTO['split_frontmatter'](text)
                self.assertEqual(json.loads(fields['related']), ['ap-0001', 'tech-docs/边界', 'ap-0002'])
                self.assertEqual(AUTO['related_ids'](text), ['ap-0001', 'tech-docs/边界', 'ap-0002'])
                self.assertEqual(body, '# Body\n\nKeep body.')
                normalized, _ = AUTO['frontmatter_lines'](text)
                self.assertIn('# annotation', normalized)
                self.assertEqual(AUTO['split_frontmatter'](text.replace('\n', '\r\n')),
                                 (fields, body))

    def test_reverse_link_replaces_entire_block_only(self):
        text = document('related:\n  - ap-0001\n  - "tech-docs/边界"')
        rewritten = AUTO['reverse_link_text'](text, 'ap-0002')
        self.assertEqual(AUTO['related_ids'](rewritten), ['ap-0001', 'tech-docs/边界', 'ap-0002'])
        self.assertNotIn('  - ', rewritten)
        self.assertIn('summary: unchanged\n---\n\n# Body\n\nKeep body.\n', rewritten)
        self.assertEqual(AUTO['reverse_link_text'](text, 'ap-0001'), text)

    def test_reverse_link_preserves_original_comments_newlines_and_file_body(self):
        for newline in ('\n', '\r\n'):
            with self.subTest(newline=repr(newline)), tempfile.TemporaryDirectory() as name:
                text = document('related:\n  - ap-0001\n# annotation\n\n  - "tech-docs/边界"').replace('\n', newline)
                path = Path(name) / 'candidate.md'
                path.write_bytes(text.encode('utf-8'))
                # Exercise the actual file writer as well as its text adapter.
                self.assertTrue(AUTO['add_reverse_link'](path, 'ap-0002'))
                rewritten = path.read_bytes().decode('utf-8')
                self.assertEqual(rewritten, AUTO['reverse_link_text'](text, 'ap-0002'))
                self.assertEqual(AUTO['related_ids'](rewritten), ['ap-0001', 'tech-docs/边界', 'ap-0002'])
                self.assertIn('# annotation' + newline + newline, rewritten)
                self.assertIn('summary: unchanged\n---\n\n# Body\n\nKeep body.\n'.replace('\n', newline), rewritten)
                first = path.read_bytes()
                self.assertFalse(AUTO['add_reverse_link'](path, 'ap-0002'))
                self.assertEqual(path.read_bytes(), first)

    def test_unsafe_or_ambiguous_shapes_remain_errors(self):
        for field in (
            'related:\n  - ap-0001\nrelated: [ap-0002]',
            'related:\n  - ap-0001\n    - ap-0002',
            'related:\n  - key: value', 'related:\n  - [ap-0001]',
            'related:\n  - !!str ap-0001', 'related:\n  - &anchor ap-0001',
            'related:\n  - *anchor', 'related:\n  - ../escape',
            'related:\n  - /absolute', 'related:\n  - "broken',
            'related: [ap-0001]\n  - ap-0002', 'other:\n  - ap-0001',
        ):
            with self.subTest(field=field):
                with self.assertRaises(AUTO['SedimentError']):
                    AUTO['split_frontmatter'](document(field))


if __name__ == '__main__':
    unittest.main()
