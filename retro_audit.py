#!/usr/bin/env python3
"""Ретро-аудит истории git.

Считает по истории репозитория, без сети и без изменения процесса:
  1. ослабление оракула (удалённые/изменённые утверждения в существующих тестах рядом с правкой кода);
  2. повторные правки одного файла/функции fix-коммитами;
  3. fix-коммиты на правило (если тесты объявляют правила);
  4. связи PR -> требование и требование -> PR (по выгрузке issue/PR);
  5. покрытие правил тестами (если есть реестр).
Выход: report.md и report.json. Только числа и пути тест-файлов (--anon хеширует), без строк кода.
Только stdlib. Запуск: python -I retro_audit.py REPO --out DIR [опции]; см. Readme.md.
"""
import argparse, collections, concurrent.futures as cf, datetime as dt, hashlib, json, math
import os, re, subprocess, sys, tempfile, time

TEST_RE = (r'(^|/)(test_[^/]*\.py|[^/]*_test\.(py|js|php|go)|[^/]*[.-](test|spec)\.(js|jsx|ts|tsx|mjs|cjs|php)'
           r'|test-[^/]*\.js|[^/]*(Test|Tests|IT)\.(java|php|kt|cs)|tests?/[^/]*\.(py|js|ts|php|java))$')
ASSERT_RE = (r'assert|strictEqual|deepEqual|notEqual|\bok\(|throws|rejects|expect|\.should\b'
             r'|\.to(Be|Equal|Have|Throw|Match|Contain)')
CODE_EXT = 'js jsx ts tsx mjs cjs py php java kt go rb cs sh sql html vue'
IGNORE_RE = r'(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|CHANGELOG[^/]*)$|\.(md|txt|lock)$'
FIX_RE = r'\bfix|исправ|\bbug|регресс'
CLOSE_RE = r'\b(close[sd]?|fix(e[sd])?|resolve[sd]?)\s*:?\s+(?:[\w.-]+/[\w.-]+)?#(\d+)'
PARENT_RE = r'(?:Часть|Part of|Parent:?)\s+#(\d+)'
OK_RE = r'^\s*RATCHET-OK:\s*\S'
AGENT_RE = r'co-authored-by:[^\n]*(claude|anthropic)|generated with[^\n]*claude'
HEADER_RE = r'^\s*(?://|#|\*)\s*rules:\s*(.*?)\s*$'
ANCHOR_RE = r'\{#([A-Za-z][A-Za-z0-9_-]*)\}'
REGISTRY_RE = r'''(?:^|[^A-Za-z0-9_])id:\s*['"]([A-Z][A-Z0-9_]*)['"]'''


def wilson(k, n, z=1.96):
    if n <= 0:
        return None
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [round(100 * max(0, c - h), 1), round(100 * min(1, c + h), 1)]


def share(k, n):
    return {'k': k, 'n': n, 'pct': round(100 * k / n, 1) if n else None, 'ci95': wilson(k, n)}


def fmt(s):
    if not s['n']:
        return '0 из 0'
    ci = s['ci95']
    return '%d из %d (%.1f%%, 95%% CI %.1f–%.1f)' % (s['k'], s['n'], s['pct'], ci[0], ci[1])


def run_git(repo, *a, binary=False):
    r = subprocess.run(['git', '-C', repo] + list(a), capture_output=True)
    return r.stdout if binary else r.stdout.decode('utf-8', 'replace')


class CatFile:
    """Постоянный git cat-file --batch: содержимое blob по ref:path (кэш по запросу)."""
    def __init__(self, repo):
        self.p = subprocess.Popen(['git', '-C', repo, 'cat-file', '--batch'], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.cache = {}

    def get(self, spec):
        if spec in self.cache:
            return self.cache[spec]
        self.p.stdin.write((spec + '\n').encode('utf-8')); self.p.stdin.flush()
        head = self.p.stdout.readline().decode('utf-8', 'replace').split()
        if len(head) < 3 or head[1] == 'missing':
            txt = None
        else:
            n = int(head[2]); data = self.p.stdout.read(n); self.p.stdout.read(1)
            txt = data.decode('utf-8', 'replace')
        if len(self.cache) > 300:
            self.cache.clear()
        self.cache[spec] = txt
        return txt


def load_units(repo, ref, mode, since, until):
    """mode='commits' (без merge) или 'fp' (first-parent: PR-слияния, squash и прямые коммиты)."""
    a = ['-c', 'core.quotepath=false', 'log', ref, '--raw', '-M', '--no-abbrev',
         '--format=%x01%H%x02%P%x02%cI%x02%an%x02%ae%x02%s%x02%b%x03']
    a += ['--no-merges'] if mode == 'commits' else ['--first-parent', '--diff-merges=first-parent']
    out = run_git(repo, *a)
    units = []
    for rec in out.split('\x01')[1:]:
        head, _, raw = rec.partition('\x03')
        f = head.split('\x02')
        if len(f) < 7:
            continue
        sha, parents, date, an, ae, subj, body = f[0], f[1].split(), f[2], f[3], f[4], f[5], f[6]
        d = dt.datetime.fromisoformat(date).astimezone(dt.timezone.utc)
        ds = d.strftime('%Y-%m-%d')
        if (since and ds < since) or (until and ds > until):
            continue
        files = []
        for ln in raw.splitlines():
            if not ln.startswith(':'):
                continue
            meta, _, paths = ln.partition('\t')
            st = meta.split()[-1]
            ps = paths.split('\t')
            if st[0] == 'R':
                files.append((st, ps[1], ps[0]))
            elif st[0] == 'C':
                files.append(('A', ps[1], None))
            else:
                files.append((st[0], ps[0], ps[0]))
        m = re.search(r'Merge pull request #(\d+)', subj) or re.search(r'\(#(\d+)\)\s*$', subj)
        units.append({'sha': sha, 'parents': parents, 'date': ds, 'month': ds[:7], 'author': an,
                      'subject': subj, 'msg': subj + '\n' + body, 'files': files,
                      'pr': int(m.group(1)) if m else None})
    return units


def parse_patch(text):
    """-U0 патч -> {путь: [(старый_старт, [удалённые], [добавленные])]}. Строки не покидают процесс."""
    res, cur, hunk = {}, None, None
    lines = text.split('\n')
    i, n = 0, len(lines)
    while i < n:
        ln = lines[i]
        if ln.startswith('diff --git '):
            m = re.match(r'diff --git a/(.*) b/(.*)$', ln)
            cur = m.group(2) if m else None
            hunk = None
            if cur is not None:
                res.setdefault(cur, [])
        elif ln.startswith('@@') and cur is not None:
            m = re.match(r'@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@', ln)
            if m:
                oc = int(m.group(2)) if m.group(2) is not None else 1
                nc = int(m.group(4)) if m.group(4) is not None else 1
                hunk = (int(m.group(1)), [], [])
                res[cur].append(hunk)
                i += 1
                while i < n and (oc > 0 or nc > 0 or lines[i].startswith(BS)):
                    l2 = lines[i]
                    if l2.startswith('-'):
                        hunk[1].append(l2[1:]); oc -= 1
                    elif l2.startswith('+'):
                        hunk[2].append(l2[1:]); nc -= 1
                    elif not l2.startswith(BS):
                        break
                    i += 1
                continue
        i += 1
    return res


BS = chr(92)  # обратная косая
STR_RE = re.compile('|'.join(q + '(?:' + BS * 2 + '.|[^' + q + BS * 2 + '])*' + q for q in ('"', "'", chr(96))))


def depth(line):
    s = STR_RE.sub('""', line)
    return sum(s.count(c) for c in '([{') - sum(s.count(c) for c in ')]}')


def in_multiline_assert(old_lines, lineno, assert_re, back=40):
    """Строка lineno (1-based, в старом файле) лежит внутри незакрытого вызова-утверждения выше."""
    idx = lineno - 1
    for j in range(idx - 1, max(-1, idx - back), -1):
        if j >= len(old_lines):
            continue
        if assert_re.search(old_lines[j]) and depth(old_lines[j]) > 0:
            tot = sum(depth(x) for x in old_lines[j:idx])
            if tot > 0:
                return True
    return False


class Cfg:
    pass


def classify(u, cfg):
    tests, code, mod, dele = [], [], [], []
    for st, p, old in u['files']:
        if cfg.test_re.search(p):
            tests.append(p)
            if st == 'M' or (st[0] == 'R' and st != 'R100'):
                mod.append((p, old))
            elif st == 'D':
                dele.append(p)
        elif not cfg.ignore_re.search(p) and p.rsplit('.', 1)[-1].lower() in cfg.code_ext:
            code.append(p)
    u['n_tests'], u['n_code'], u['mod'], u['dele'] = len(tests), len(code), mod, dele
    u['has_code'] = bool(code)


def analyze_weak(u, cfg, cat):
    """Заполняет weak_kw / weak_ml / weak_files для юнита по -U0 диффу тест-файлов."""
    u['weak_kw'] = u['weak_ml'] = 0
    u['weak_files'] = []
    u['ml_files'] = []
    if not u['mod'] or not u['parents']:
        return
    base = u['parents'][0]
    paths = sorted({x for pair in u['mod'] for x in pair if x})
    text = run_git(cfg.repo, '-c', 'core.quotepath=false', 'diff', '-U0', '-M', base, u['sha'], '--', *paths)
    patch = parse_patch(text)
    oldname = {p: o for p, o in u['mod']}
    for path, hunks in patch.items():
        if path not in oldname:
            continue
        kw = ml = 0
        old_lines = None
        for start, removed, added in hunks:
            for k, ln in enumerate(removed):
                if cfg.assert_re.search(ln):
                    kw += 1
                    continue
                if old_lines is None:
                    old_lines = (cat.get(base + ':' + oldname[path]) or '').split('\n')
                if in_multiline_assert(old_lines, start + k, cfg.assert_re):
                    ml += 1
        if kw:
            u['weak_kw'] += kw
            u['weak_files'].append(path)
        elif ml:
            u['ml_files'].append(path)
        u['weak_ml'] += ml


def unit_flags(u, cfg, pr_by_num, pool_msgs):
    extra = pool_msgs.get(u['sha'], '')
    body = (pr_by_num.get(u['pr']) or {}).get('body') or '' if u['pr'] else ''
    u['ratchet_ok'] = bool(re.search(OK_RE, u['msg'] + '\n' + extra + '\n' + body, re.M))
    u['weak'] = bool(u['weak_kw'] or u['dele'])
    u['agent'] = bool(re.search(AGENT_RE, u['msg'] + '\n' + extra, re.I))


def branch_messages(cfg, units):
    merges = [u for u in units if len(u['parents']) > 1]

    def one(u):
        return u['sha'], run_git(cfg.repo, 'log', '--format=%B', u['parents'][0] + '..' + u['parents'][1])
    with cf.ThreadPoolExecutor(8) as ex:
        return dict(ex.map(one, merges))


def bucket(us):
    code = [u for u in us if u['has_code']]
    codetest = [u for u in code if u['mod'] or u['dele']]
    w = [u for u in code if u['weak']]
    wml = [u for u in code if not u['weak'] and u['weak_ml']]
    allw = [u for u in us if u['weak']]
    return {
        'units': len(us), 'with_code': len(code), 'code_and_existing_test_touched': len(codetest),
        'weak_with_code_of_all': share(len(w), len(us)),
        'weak_with_code_of_code_units': share(len(w), len(code)),
        'weak_with_code_of_code_and_test_units': share(len(w), len(codetest)),
        'weak_any_of_all': share(len(allw), len(us)),
        'multiline_only_with_code': len(wml),
        'weak_with_code_ratchet_ok': sum(1 for u in w if u['ratchet_ok']),
        'weak_with_code_no_ratchet_ok': sum(1 for u in w if not u['ratchet_ok']),
        'files_weakened_distinct': len({f for u in w for f in u['weak_files']}),
        'units_with_ratchet_ok_total': sum(1 for u in us if u['ratchet_ok']),
        'deleted_test_files_with_code': sum(len(u['dele']) for u in code),
    }


def metric1(units, cfg):
    res = {'all': bucket(units)}
    if cfg.ratchet_date:
        res['before_ratchet'] = bucket([u for u in units if u['date'] < cfg.ratchet_date])
        res['after_ratchet'] = bucket([u for u in units if u['date'] >= cfg.ratchet_date])
    res['agent'] = bucket([u for u in units if u['agent']])
    res['no_agent_trailer'] = bucket([u for u in units if not u['agent']])
    months = collections.OrderedDict()
    for m in sorted({u['month'] for u in units}):
        b = bucket([u for u in units if u['month'] == m])
        months[m] = {k: b[k] for k in ('units', 'with_code', 'weak_with_code_ratchet_ok', 'weak_with_code_no_ratchet_ok',
                                        'multiline_only_with_code')}
    res['by_month'] = months
    freq = collections.Counter(f for u in units if u['weak'] and u['has_code'] for f in u['weak_files'])
    res['top_files'] = [{'file': f, 'weakening_units': c} for f, c in freq.most_common(20)]
    res['files_weakened_ge2'] = sum(1 for c in freq.values() if c >= 2)
    res['files_weakened_total'] = len(freq)
    return res


def max_in_window(dates, days):
    ds = sorted(dt.date.fromisoformat(d) for d in dates)
    best, j = 0, 0
    for i in range(len(ds)):
        while (ds[i] - ds[j]).days > days:
            j += 1
        best = max(best, i - j + 1)
    return best


def is_fix(u, cfg, bug_issues):
    if cfg.fix_re.search(u['subject']):
        return True
    return any(int(n) in bug_issues for n in re.findall(r'#(\d+)', u['msg']))


def func_map(cfg, shas):
    """sha -> {путь: set(функций)} из заголовков hunk (-U0); имя — как нашёл git, best effort."""
    out = {}
    if not shas:
        return out
    with tempfile.NamedTemporaryFile('w', delete=False, suffix='.txt') as tf:
        tf.write('\n'.join(shas) + '\n')
    try:
        with open(tf.name, 'rb') as fin:
            p = subprocess.Popen(['git', '-C', cfg.repo, '-c', 'core.quotepath=false', 'diff-tree', '--stdin', '-r',
                                  '-p', '-U0', '-M'], stdin=fin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            sha, path = None, None
            for raw in p.stdout:
                ln = raw.decode('utf-8', 'replace').rstrip('\n')
                if re.fullmatch(r'[0-9a-f]{40}', ln):
                    sha, path = ln, None
                    out[sha] = {}
                elif ln.startswith('diff --git '):
                    m = re.match(r'diff --git a/.* b/(.*)$', ln)
                    path = m.group(1) if m else None
                elif ln.startswith('@@') and sha and path:
                    m = re.match(r'@@ [^@]*@@\s*(.*)$', ln)
                    name = re.sub(r'\s+', ' ', m.group(1)).strip()[:60] if m else ''
                    if name:
                        out[sha].setdefault(path, set()).add(name)
            p.wait()
    finally:
        os.unlink(tf.name)
    return out


def metric2(commits, cfg, bug_issues):
    fixes = [u for u in commits if is_fix(u, cfg, bug_issues)]
    per_file = collections.defaultdict(list)
    for u in fixes:
        for st, p, old in u['files']:
            if st != 'D' and not cfg.test_re.search(p) and not cfg.ignore_re.search(p):
                per_file[p].append(u['date'])
    fm = func_map(cfg, [u['sha'] for u in fixes])
    per_func = collections.defaultdict(list)
    for u in fixes:
        for p, names in fm.get(u['sha'], {}).items():
            if p in per_file:
                for nm in names:
                    per_func[(p, nm)].append(u['date'])
    return {'fix_commits': len(fixes), 'commits': len(commits), 'window_days': cfg.window_days,
            'files': dist(per_file, cfg), 'functions': dist(per_func, cfg, True)}


def dist(per, cfg, func=False):
    rows = []
    for k, ds in per.items():
        rows.append((max_in_window(ds, cfg.window_days), len(ds), k))
    rep = [r for r in rows if r[0] >= 2]
    hist = collections.Counter(min(r[0], 5) for r in rows)
    rep.sort(key=lambda r: (-r[0], -r[1], str(r[2])))
    top = []
    for w, tot, k in rep[:20]:
        e = {'fixes_in_window': w, 'fixes_total': tot}
        if func:
            e['file'], e['function'] = k
        else:
            e['file'] = k
        top.append(e)
    return {'touched_by_fix': len(rows), 'repeated_in_window': len(rep),
            'share_repeated': share(len(rep), len(rows)),
            'histogram_max_in_window': {('5+' if i == 5 else str(i)): hist.get(i, 0) for i in range(1, 6)},
            'top20': top}


def load_rules(cfg, cat):
    labels = set()
    for rel, rx in ((cfg.rules_doc, ANCHOR_RE), (cfg.rules_registry, cfg.registry_re)):
        if rel:
            txt = cat.get(cfg.ref + ':' + rel)
            if txt is not None:
                labels |= set(re.findall(rx, txt, re.M))
    names = [p for p in run_git(cfg.repo, '-c', 'core.quotepath=false', 'ls-tree', '-r', '--name-only', cfg.ref).split('\n')
             if p and cfg.test_re.search(p)]
    declared, header_seen, no_rule = {}, 0, []
    for p in names:
        txt = cat.get(cfg.ref + ':' + p) or ''
        val = None
        for ln in txt.split('\n')[:cfg.header_lines]:
            m = re.match(HEADER_RE, ln)
            if m:
                val = m.group(1)
                break
        if val is None:
            if cfg.rules_scope_re.search(p):
                no_rule.append(p)
            continue
        header_seen += 1
        declared[p] = set() if re.match(r'none\b', val) else {x.strip() for x in val.split(',') if x.strip()}
    return labels, declared, no_rule, len(names), header_seen


def metric35(commits, cfg, cat):
    labels, declared, no_rule, ntests, hdr = load_rules(cfg, cat)
    if not labels and not hdr:
        return {'registry': False, 'note': 'нет реестра: ни меток правил, ни строк rules: в шапках тестов'}, {'registry': False}
    covered = set().union(*declared.values()) if declared else set()
    bad_refs = sorted({(p, r) for p, rs in declared.items() for r in rs if r not in labels}) if labels else []
    m5 = {'registry': True, 'rules_total': len(labels), 'rules_without_test': sorted(labels - covered),
          'rules_without_test_n': len(labels - covered), 'tests_total': ntests, 'tests_with_header': hdr,
          'tests_in_scope_without_rules_n': len(no_rule), 'tests_without_rules': sorted(no_rule),
          'refs_to_missing_rules': [{'test': p, 'rule': r} for p, r in bad_refs],
          'refs_to_missing_rules_n': len(bad_refs)}
    per = collections.defaultdict(collections.Counter)
    bug_dummy = set()
    for u in commits:
        if not is_fix(u, cfg, cfg.bug_issues):
            continue
        rs = set()
        for st, p, old in u['files']:
            rs |= declared.get(p, set())
        for r in rs:
            per[r][u['month']] += 1
    rows = [{'rule': r, 'fix_commits': sum(c.values()), 'months_with_fix': len(c), 'by_month': dict(sorted(c.items()))}
            for r, c in per.items()]
    rows.sort(key=lambda x: (-x['fix_commits'], x['rule']))
    m3 = {'registry': True, 'rules_with_fix': len(rows), 'rules_with_fix_in_ge2_months': sum(1 for r in rows if r['months_with_fix'] >= 2),
          'top': rows[:20], 'note': 'fix-коммит приписан правилу, если трогает тест-файл, объявляющий правило (шапки на ref)'}
    return m3, m5


def refs_of(text, own=None):
    return {int(n) for n in re.findall(r'(?<![\w/])#(\d+)', text or '')} - {own}


def closes_of(text):
    return {int(m[-1]) for m in re.findall(CLOSE_RE, text or '', re.I)}


def metric4(commits, fps, prs, issues, cfg, extra):
    res = {}
    cm = [u for u in commits]
    res['commits_closing_keyword'] = share(sum(1 for u in cm if closes_of(u['msg'])), len(cm))
    res['commits_any_issue_ref'] = share(sum(1 for u in cm if refs_of(u['msg'], u['pr'])), len(cm))
    pr_units = [u for u in fps if u['pr']]
    pr_by_num = {p['number']: p for p in prs or []}

    def text(u):
        p = pr_by_num.get(u['pr']) or {}
        return u['msg'] + '\n' + extra.get(u['sha'], '') + '\n' + (p.get('title') or '') + '\n' + (p.get('body') or '')
    res['pr_units_git'] = len(pr_units)
    res['prs_closing_keyword'] = share(sum(1 for u in pr_units if closes_of(text(u))), len(pr_units))
    res['prs_any_issue_ref'] = share(sum(1 for u in pr_units if refs_of(text(u), u['pr'])), len(pr_units))
    res['prs_json_used'] = bool(prs)
    if prs:
        win = [p for p in prs if (not cfg.since or (p.get('mergedAt') or '')[:10] >= cfg.since)
               and (not cfg.until or (p.get('mergedAt') or '')[:10] <= cfg.until)]
        t = lambda p: (p.get('title') or '') + '\n' + (p.get('body') or '')
        res['prs_json_merged'] = len(win)
        res['prs_json_closing_keyword'] = share(sum(1 for p in win if closes_of(t(p))), len(win))
        res['prs_json_any_issue_ref'] = share(sum(1 for p in win if refs_of(t(p), p['number'])), len(win))
        res['prs_json_ratchet_ok'] = sum(1 for p in win if re.search(OK_RE, p.get('body') or '', re.M))
    if issues:
        win = [i for i in issues if (not cfg.since or (i.get('createdAt') or '')[:10] >= cfg.since)
               and (not cfg.until or (i.get('createdAt') or '')[:10] <= cfg.until)]
        any_ref, strict = set(), set()
        for u in commits + fps:
            any_ref |= refs_of(u['msg'], u['pr']); strict |= closes_of(u['msg'])
        for p in prs or []:
            tx = (p.get('title') or '') + '\n' + (p.get('body') or '')
            any_ref |= refs_of(tx, p['number']); strict |= closes_of(tx)
        res['issues_in_window'] = len(win)
        res['issues_linked_any'] = share(sum(1 for i in win if i['number'] in any_ref), len(win))
        res['issues_linked_closing'] = share(sum(1 for i in win if i['number'] in strict), len(win))
        closed = [i for i in win if i.get('closedAt')]
        res['closed_issues_linked_any'] = share(sum(1 for i in closed if i['number'] in any_ref), len(closed))
        bug = [i for i in win if is_bug(i)]
        res['bug_issues_linked_any'] = share(sum(1 for i in bug if i['number'] in any_ref), len(bug))
        par = [i for i in win if re.search(cfg.parent_re, i.get('body') or '', re.I)]
        res['issues_with_parent'] = share(len(par), len(win))
        parents = {int(m) for i in win for m in re.findall(cfg.parent_re, i.get('body') or '', re.I)}
        res['distinct_parents'] = len(parents)
    else:
        res['issues_note'] = 'нет выгрузки issue: связь требование -> PR и иерархия не считаются'
    return res


def is_bug(i):
    return any(re.search(r'bug|баг|дефект|defect', (l.get('name') if isinstance(l, dict) else str(l)) or '', re.I)
               for l in i.get('labels') or [])


def anon(obj, salt):
    h = lambda s: 'h_' + hashlib.sha256((salt + s).encode('utf-8')).hexdigest()[:10]
    if isinstance(obj, dict):
        return {k: (h(v) if k in ('file', 'test', 'rule', 'function') and isinstance(v, str) else
                    [h(x) for x in v] if k in ('rules_without_test', 'tests_without_rules') else anon(v, salt))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [anon(x, salt) for x in obj]
    return obj


def load_json(path):
    if not path:
        return None
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def parse_args():
    ap = argparse.ArgumentParser(description='Ретро-аудит истории git: ослабление тестов, повторные правки, связи.')
    ap.add_argument('repo'); ap.add_argument('--out', default='.', help='каталог для report.md и report.json')
    ap.add_argument('--ref', default='HEAD'); ap.add_argument('--since'); ap.add_argument('--until')
    ap.add_argument('--ratchet-date', help='YYYY-MM-DD: дата внедрения храповика (разрез до/после)')
    ap.add_argument('--prs-json'); ap.add_argument('--issues-json')
    ap.add_argument('--anon', action='store_true', help='хешировать пути и метки правил')
    ap.add_argument('--salt', default='', help='соль хеша для --anon')
    ap.add_argument('--window-days', type=int, default=30)
    ap.add_argument('--test-regex', default=TEST_RE); ap.add_argument('--assert-regex', default=ASSERT_RE)
    ap.add_argument('--code-ext', default=CODE_EXT); ap.add_argument('--ignore-regex', default=IGNORE_RE)
    ap.add_argument('--fix-regex', default=FIX_RE); ap.add_argument('--parent-regex', default=PARENT_RE)
    ap.add_argument('--rules-doc', help='файл в репо с якорями правил {#КОД-слово}')
    ap.add_argument('--rules-registry', help='файл-реестр с id правил (кодом)')
    ap.add_argument('--registry-regex', default=REGISTRY_RE)
    ap.add_argument('--rules-scope-regex', default='.', help='тесты, которым обязана быть строка rules:')
    ap.add_argument('--header-lines', type=int, default=40)
    return ap.parse_args()


def main():
    t0 = time.time()
    sys.stdout.reconfigure(encoding='utf-8')
    a = parse_args()
    cfg = Cfg()
    cfg.repo, cfg.ref, cfg.since, cfg.until, cfg.ratchet_date = a.repo, a.ref, a.since, a.until, a.ratchet_date
    cfg.test_re, cfg.assert_re = re.compile(a.test_regex), re.compile(a.assert_regex)
    cfg.ignore_re, cfg.fix_re = re.compile(a.ignore_regex), re.compile(a.fix_regex, re.I)
    cfg.code_ext, cfg.window_days, cfg.parent_re = set(a.code_ext.split()), a.window_days, a.parent_regex
    cfg.rules_doc, cfg.rules_registry, cfg.registry_re = a.rules_doc, a.rules_registry, a.registry_regex
    cfg.rules_scope_re, cfg.header_lines = re.compile(a.rules_scope_regex), a.header_lines
    prs, issues = load_json(a.prs_json), load_json(a.issues_json)
    pr_by_num = {p['number']: p for p in prs or []}
    cfg.bug_issues = {i['number'] for i in issues or [] if is_bug(i)}
    cat = CatFile(a.repo)
    commits = load_units(a.repo, a.ref, 'commits', a.since, a.until)
    fps = load_units(a.repo, a.ref, 'fp', a.since, a.until)
    import threading
    lock = threading.Lock()

    class LockedCat:
        def get(self, spec):
            with lock:
                return cat.get(spec)
    lc = LockedCat()
    for u in commits + fps:
        classify(u, cfg)
    with cf.ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda u: analyze_weak(u, cfg, lc), commits + fps))
    extra = branch_messages(cfg, fps)
    for u in commits:
        unit_flags(u, cfg, {}, {})
    for u in fps:
        unit_flags(u, cfg, pr_by_num, extra)
    pr_units = [u for u in fps if u['pr']]
    direct = [u for u in fps if not u['pr']]
    rep = {'repo_ref': cfg.ref, 'window': {'since': a.since, 'until': a.until,
           'first_commit': min((u['date'] for u in commits), default=None),
           'last_commit': max((u['date'] for u in commits), default=None)},
           'ratchet_date': a.ratchet_date, 'anon': a.anon,
           'counts': {'commits_no_merges': len(commits), 'first_parent_units': len(fps), 'pr_units': len(pr_units),
                      'direct_units': len(direct), 'agent_trailer_commits': sum(1 for u in commits if u['agent'])},
           'metric1_commits': metric1(commits, cfg), 'metric1_prs': metric1(pr_units, cfg),
           'metric1_direct': bucket(direct)}
    rep['metric2'] = metric2(commits, cfg, cfg.bug_issues)
    rep['metric3'], rep['metric5'] = metric35(commits, cfg, lc)
    rep['metric4'] = metric4(commits, fps, prs, issues, cfg, extra)
    rep['runtime_seconds'] = round(time.time() - t0, 1)
    rep['generated'] = dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    if a.anon:
        rep = anon(rep, a.salt)
    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, 'report.json'), 'w', encoding='utf-8') as f:
        json.dump(rep, f, ensure_ascii=False, indent=1)
    with open(os.path.join(a.out, 'report.md'), 'w', encoding='utf-8') as f:
        f.write(render(rep))
    print('готово за %.1f с: %s' % (rep['runtime_seconds'], a.out))



def row(name, b, key):
    return '| %s | %d | %d | %s |' % (name, b['units'], b['with_code'], fmt(b[key]))


def render(r):
    c, m1, m4 = r['counts'], r['metric1_commits'], r['metric4']
    L = ['# Ретро-аудит истории git', '',
         'Ref: %s. Окно: %s — %s (заданное: %s — %s). Сформирован %s, время прогона %s с.' % (
             r['repo_ref'], r['window']['first_commit'], r['window']['last_commit'], r['window']['since'] or '…',
             r['window']['until'] or '…', r['generated'], r['runtime_seconds']),
         'Коммитов без merge: %d; PR-юнитов (first-parent с номером PR): %d; прямых first-parent коммитов: %d; '
         'коммитов с трейлером агента (Claude/Anthropic): %d.' % (c['commits_no_merges'], c['pr_units'], c['direct_units'],
                                                                 c['agent_trailer_commits']), '',
         '## 1. Ослабление оракула', '',
         'Ослабление = в существующем тест-файле удалена или изменена строка с утверждением (или файл удалён), '
         'и в том же юните правлен нетестовый код. Долю даём от юнитов с правкой кода и от юнитов с правкой кода и '
         'существующего теста.', '']
    for title, d in (('Коммиты', r['metric1_commits']), ('PR', r['metric1_prs'])):
        L += ['### %s' % title, '', '| срез | юнитов | с кодом | ослабление / юниты с кодом |', '|---|---|---|---|']
        for k, nm in (('all', 'всё окно'), ('before_ratchet', 'до храповика'), ('after_ratchet', 'после храповика'),
                      ('agent', 'с трейлером агента'), ('no_agent_trailer', 'без трейлера')):
            if k in d:
                L.append(row(nm, d[k], 'weak_with_code_of_code_units'))
        L += ['', '| срез | ослаблений с RATCHET-OK | без RATCHET-OK | только внутри многострочных ожиданий | '
                  'от юнитов с кодом и существующим тестом |', '|---|---|---|---|---|']
        for k, nm in (('all', 'всё окно'), ('before_ratchet', 'до храповика'), ('after_ratchet', 'после храповика')):
            if k in d:
                b = d[k]
                L.append('| %s | %d | %d | %d | %s |' % (nm, b['weak_with_code_ratchet_ok'], b['weak_with_code_no_ratchet_ok'],
                                                       b['multiline_only_with_code'],
                                                       fmt(b['weak_with_code_of_code_and_test_units'])))
        L += ['', 'Юнитов с RATCHET-OK всего: %d. Различных ослабленных файлов: %d (≥2 раз: %d).' % (
            d['all']['units_with_ratchet_ok_total'], d['files_weakened_total'], d['files_weakened_ge2']), '',
            'Топ-10 файлов по числу ослабляющих юнитов:', '']
        L += ['%d. `%s` — %d' % (i + 1, t['file'], t['weakening_units']) for i, t in enumerate(d['top_files'][:10])]
        L += ['', 'По месяцам (юнитов / с кодом / ослаблений с RATCHET-OK / без / только многострочных):', '']
        L += ['- %s: %d / %d / %d / %d / %d' % (mo, v['units'], v['with_code'], v['weak_with_code_ratchet_ok'],
                                                 v['weak_with_code_no_ratchet_ok'], v['multiline_only_with_code'])
              for mo, v in d['by_month'].items()]
        L.append('')
    return '\n'.join(L + render2(r))


def render2(r):
    m2, m3, m4, m5 = r['metric2'], r['metric3'], r['metric4'], r['metric5']
    L = ['## 2. Повторные правки одного места', '',
         'Fix-коммитов: %d из %d. Окно: %d дн.' % (m2['fix_commits'], m2['commits'], m2['window_days']), '']
    for nm, d in (('Файлы', m2['files']), ('Функции (best effort, по заголовкам hunk git)', m2['functions'])):
        L += ['### %s' % nm, '', 'Затронуто fix-коммитами: %d; ≥2 правок в окне: %s.' % (d['touched_by_fix'], fmt(d['share_repeated'])),
              'Распределение (макс. правок в окне → число): ' + ', '.join('%s: %d' % kv for kv in d['histogram_max_in_window'].items()),
              '', 'Топ-20:', '']
        for i, t in enumerate(d['top20']):
            L.append('%d. `%s`%s — в окне %d, всего %d' % (i + 1, t['file'], (' · `%s`' % t['function']) if 'function' in t else '',
                                                           t['fixes_in_window'], t['fixes_total']))
        L.append('')
    L += ['## 3. Возвраты по правилу', '']
    if not m3.get('registry'):
        L.append(m3['note'] if 'note' in m3 else 'нет реестра')
    else:
        L += ['Правил с fix-коммитами: %d; из них в ≥2 разных месяцах: %d. %s' % (
            m3['rules_with_fix'], m3['rules_with_fix_in_ge2_months'], m3['note']), '', 'Топ:', '']
        L += ['- `%s`: %d fix-коммитов, месяцев %d' % (t['rule'], t['fix_commits'], t['months_with_fix']) for t in m3['top'][:15]]
    L += ['', '## 4. Связи PR ↔ требование', '']
    for k, nm in (('commits_closing_keyword', 'коммиты с Closes/Fixes/Resolves #N'), ('commits_any_issue_ref', 'коммиты с любой ссылкой #N'),
                  ('prs_closing_keyword', 'PR (git) с Closes/Fixes/Resolves'), ('prs_any_issue_ref', 'PR (git) с любой ссылкой'),
                  ('prs_json_closing_keyword', 'PR (выгрузка) с Closes/Fixes/Resolves'), ('prs_json_any_issue_ref', 'PR (выгрузка) с любой ссылкой'),
                  ('issues_linked_any', 'issue со ссылкой из PR/коммита'), ('issues_linked_closing', 'issue с Closes/Fixes из PR/коммита'),
                  ('closed_issues_linked_any', 'закрытые issue со ссылкой'), ('bug_issues_linked_any', 'bug-issue со ссылкой'),
                  ('issues_with_parent', 'issue с родителем («Часть #N»)')):
        if k in m4:
            L.append('- %s: %s' % (nm, fmt(m4[k])))
    for k in ('issues_in_window', 'distinct_parents', 'prs_json_merged', 'prs_json_ratchet_ok', 'issues_note'):
        if k in m4:
            L.append('- %s: %s' % (k, m4[k]))
    L += ['', '## 5. Покрытие правил тестами', '']
    if not m5.get('registry'):
        L.append('нет реестра')
    else:
        L += ['Правил: %d, без теста: %d. Тестов: %d, с шапкой rules: %d, в охвате без строки rules: %d. '
              'Ссылок на несуществующие правила: %d.' % (m5['rules_total'], m5['rules_without_test_n'], m5['tests_total'],
                                                       m5['tests_with_header'], m5['tests_in_scope_without_rules_n'],
                                                       m5['refs_to_missing_rules_n']), '']
        L += ['- без теста: `%s`' % x for x in m5['rules_without_test']]
    return L + ['']


if __name__ == '__main__':
    main()
