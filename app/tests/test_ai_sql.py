# -*- coding: utf-8 -*-
"""v12.10.0 SQL-First 分析引擎单元测试（纯标准库，不依赖外部模型）。

覆盖：
1. 只读连接硬保证（写 SQL 在连接层就失败）
2. SQL 校验（首词白名单 / 多语句 / 危险关键字 / 强制 LIMIT）
3. schema 剪枝（只给 top N 表，不全量 dump）
4. 结果渲染（总行数声明，超限标注）
5. SQL 生成失败时的回落路径（返回 None 由调用方兜底）
"""

import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ai_sql


def _make_db(path, rows=500):
    conn = sqlite3.connect(path)
    conn.execute('CREATE TABLE perf (id INTEGER PRIMARY KEY, module TEXT, status TEXT, amount REAL, created_at TEXT)')
    conn.executemany('INSERT INTO perf (module,status,amount,created_at) VALUES (?,?,?,?)',
                     [('M%d' % (i % 4), '通过' if i % 3 else '失败', float(i % 100), '2026-10-%02d' % (i % 28 + 1))
                      for i in range(rows)])
    conn.execute('CREATE TABLE tiny (id INTEGER PRIMARY KEY, name TEXT)')
    conn.execute("INSERT INTO tiny (name) VALUES ('a')")
    conn.commit()
    conn.close()


class TestReadOnly(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, 't.db')
        _make_db(self.db)

    def test_write_blocked_by_readonly_conn(self):
        """模型若生成写语句，即使绕过词法校验也执行不了（连接层只读）。"""
        conn = ai_sql._ro_conn(self.db)
        with self.assertRaises(sqlite3.OperationalError):
            conn.execute('DELETE FROM perf')
        conn.close()

    def test_select_ok(self):
        conn = ai_sql._ro_conn(self.db)
        n = conn.execute('SELECT COUNT(*) FROM perf').fetchone()[0]
        conn.close()
        self.assertEqual(n, 500)


class TestValidate(unittest.TestCase):
    def test_deny_write(self):
        for sql in ('DELETE FROM perf', 'UPDATE perf SET amount=1', 'DROP TABLE perf',
                    'PRAGMA table_info(perf)', 'ATTACH DATABASE "x" AS y'):
            ok, reason, _ = ai_sql.validate_sql(sql)
            self.assertFalse(ok, sql)

    def test_deny_multi_statement(self):
        ok, reason, _ = ai_sql.validate_sql('SELECT 1; DROP TABLE perf')
        self.assertFalse(ok)

    def test_force_limit(self):
        ok, _, s = ai_sql.validate_sql('SELECT status, COUNT(*) FROM perf GROUP BY status')
        self.assertTrue(ok)
        self.assertIn('LIMIT %d' % ai_sql.MAX_RESULT_ROWS, s)

    def test_clamp_huge_limit(self):
        ok, _, s = ai_sql.validate_sql('SELECT * FROM perf LIMIT 999999')
        self.assertTrue(ok)
        self.assertIn('LIMIT %d' % ai_sql.MAX_RESULT_ROWS, s)

    def test_extract_from_fenced_block(self):
        raw = '说明文字\n```sql\nSELECT COUNT(*) AS c FROM perf\n```\n尾巴'
        self.assertEqual(ai_sql.extract_sql(raw), 'SELECT COUNT(*) AS c FROM perf')


class TestSchemaPrune(unittest.TestCase):
    def test_top_n_not_full_dump(self):
        tmp = tempfile.mkdtemp()
        db = os.path.join(tmp, 't.db')
        conn = sqlite3.connect(db)
        for i in range(20):
            conn.execute('CREATE TABLE t%d (id INTEGER PRIMARY KEY, module TEXT, amount REAL)' % i)
        conn.commit(); conn.close()
        cats = ai_sql.list_tables(db)
        self.assertGreaterEqual(len(cats), 20)
        top = ai_sql.score_tables('module 金额合计', cats, {})
        self.assertLessEqual(len(top), 6, '必须剪枝，不能把全库 schema 塞进 prompt')

    def test_schema_text_has_counts_and_samples(self):
        tmp = tempfile.mkdtemp()
        db = os.path.join(tmp, 't.db')
        _make_db(db)
        cats = ai_sql.list_tables(db)
        counts = {'perf': 500}
        schema = ai_sql.render_schema([c for c in cats if c['table'] == 'perf'], counts,
                                      {'perf': {'module': ['M0', 'M1']}})
        self.assertIn('表 perf', schema)
        self.assertIn('500', schema)
        self.assertIn('M0', schema)


class TestRunAndRender(unittest.TestCase):
    def test_run_and_total(self):
        tmp = tempfile.mkdtemp()
        db = os.path.join(tmp, 't.db')
        _make_db(db)
        cols, rows, total, err = ai_sql.run_sql(db, 'SELECT * FROM (SELECT module, COUNT(*) c FROM perf GROUP BY module) LIMIT 200')
        self.assertIsNone(err)
        self.assertEqual(total, 4)
        self.assertEqual(len(rows), 4)
        txt = ai_sql.render_result(cols, rows, total, False)
        self.assertIn('共 4 行', txt)

    def test_bad_sql_returns_error(self):
        tmp = tempfile.mkdtemp()
        db = os.path.join(tmp, 't.db')
        _make_db(db)
        cols, rows, total, err = ai_sql.run_sql(db, 'SELECT nope FROM perf')
        self.assertIsNotNone(err)


class TestScopeFilter(unittest.TestCase):
    """v12.10.1 指定插件/功能的数据范围：主库只保留该插件登记的表。"""

    def test_only_main_tables_filters_schema(self):
        tmp = tempfile.mkdtemp()
        db = os.path.join(tmp, 't.db')
        _make_db(db)                       # 有 perf / tiny 两张表
        cats = ai_sql.list_tables(db)
        self.assertGreaterEqual(len(cats), 2)
        called = {'prompt': ''}

        def model(prompt, n):
            called['prompt'] = prompt
            return 'SELECT COUNT(*) c FROM perf'

        out = ai_sql.sql_context('多少条', [('主库', db)], model, only_main_tables={'perf'})
        self.assertIsNotNone(out)
        self.assertIn('perf', called['prompt'])
        self.assertNotIn('tiny', called['prompt'], '未被授权的表不能出现在 prompt 里')

    def test_empty_whitelist_returns_none(self):
        tmp = tempfile.mkdtemp()
        db = os.path.join(tmp, 't.db')
        _make_db(db)
        out = ai_sql.sql_context('多少条', [('主库', db)], lambda p, n: 'SELECT 1',
                                 only_main_tables=set())
        self.assertIsNone(out, '限定范围内没有表时应回落，而不是越权扫全库')


class TestFallback(unittest.TestCase):
    def test_model_failure_returns_none(self):
        tmp = tempfile.mkdtemp()
        db = os.path.join(tmp, 't.db')
        _make_db(db)

        def bad_model(prompt, n):
            return '抱歉，我无法生成'

        out = ai_sql.sql_context('各模块多少条', [('主库', db)], bad_model)
        self.assertIsNone(out, '模型不给 SQL 时必须回落，不能编造结果')

    def test_model_ok_context_contains_sql_and_rows(self):
        tmp = tempfile.mkdtemp()
        db = os.path.join(tmp, 't.db')
        _make_db(db)

        def good_model(prompt, n):
            return 'SELECT module, COUNT(*) cnt FROM perf GROUP BY module ORDER BY cnt DESC'

        out = ai_sql.sql_context('各模块多少条', [('主库', db)], good_model)
        self.assertIsNotNone(out)
        self.assertIn('SQL-First', out)
        self.assertIn('COUNT(*)', out)
        self.assertIn('共 4 行', out)


if __name__ == '__main__':
    unittest.main(verbosity=2)
