#!/usr/bin/env python3
"""deep_read.py — 精选条目一手讨论深读（第一期，2026-12-15）

挂在 summarize_top10 之后跑：取当日精选 5 条（与首页同口径：有 ai_summary、
按 ai_score 排、topic 去重），去公开 API 找一手讨论，归纳成
「口碑 / 争议 / 实测」三行写回 v4 数据的 deep_read 字段。

数据源（全部免登录、标准库 urllib，不加依赖）：
- GitHub 公开 API：条目本身是 GitHub 链接就读该仓 + 最近 issue；
  否则按 topic 搜仓库。未认证 60 次/小时，撞限就跳过这一路。
- V2EX 公开 API：热门 + programmer 节点，按 topic 关键词过滤标题。
- B站公开 API：热门 + 科技分区排行，按关键词过滤标题。
  （B站搜索接口对机房 IP 返回验证页，2026-12-15 实测，不用。）
- X/FxEmbed 裸连被 Cloudflare 拦（2026-12-15 实测 403），第一期不做。

口径：
- 没料就不写，绝不编；每行归纳必须对得回来历 sources 里的链接。
- 全模块失败隔离：任何异常只打 DEEP_READ_SKIP，不拖垮构建。
- 只在北京时间早晚两轮跑（05–08 点、19–22 点），其余轮次复用缓存；
  DEEP_READ_FORCE=1 可强制。缓存 src/data/deep-read-cache.json，24 小时。
- LLM 用现有 AGNES Key；没 Key 时只落 sources，三行留空。
"""
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

CST = timezone(timedelta(hours=8))
UA = {'User-Agent': 'daily-deep-read/1.0 (daily.dianda.dpdns.org)'}
CACHE_PATH = Path('src/data/deep-read-cache.json')
CACHE_TTL = 24 * 3600


def _get_json(url, headers=None, timeout=15):
    req = urllib.request.Request(url, headers={**UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8', 'replace'))


def _keyword(item):
    topic = (item.get('topic') or '').strip()
    if topic:
        return topic
    title = (item.get('ai_title') or item.get('title') or '').strip()
    # 取标题里最长的英文/数字词组；没有就返回空，宁缺毋滥不硬凑关键词
    m = re.findall(r'[A-Za-z][A-Za-z0-9.\-]{2,}', title)
    if m:
        return max(m, key=len)
    return ''


def _match(text, keyword):
    if not text or not keyword:
        return False
    return keyword.lower() in text.lower()


_STOP = {'the', 'and', 'for', 'with', 'from', 'that', 'this', 'will',
         'has', 'have', 'are', 'was', 'were', 'its', 'new', 'says',
         'said', 'over', 'after', 'into', 'about', 'more', 'than'}


def _extra_terms(item, keyword):
    """条目标题里除关键词外的区分词（英文词），用来判来历是不是讲同一件事。
    2026-12-16 首跑教训：只用 topic（如 OpenAI）搜，捞回同公司别的话题，
    归纳串到别的新闻上。原文标题多为英文，正好拿来对英文来历。"""
    text = ' '.join(str(item.get(k) or '') for k in ('title', 'ai_title'))
    kw = keyword.lower()
    terms = []
    for w in re.findall(r'[A-Za-z][A-Za-z0-9.\-]{2,}', text):
        lw = w.lower().strip('.-')
        if lw in _STOP or lw == kw or kw in lw or lw in kw:
            continue
        if lw not in terms:
            terms.append(lw)
    return terms[:8]


def _relevant(item, keyword, source):
    """来历须与条目共享至少一个区分词；条目本身的 GitHub 仓直接放行。
    条目没有区分词（纯中文标题）时无法判断，放行靠归纳 prompt 把关。"""
    if source.get('platform') in ('GitHub', 'GitHub Issue') and \
            'github.com' in (item.get('url') or ''):
        return True
    terms = _extra_terms(item, keyword)
    if not terms:
        return True
    hay = (source.get('title', '') + ' ' + source.get('text', '')).lower()
    return any(t in hay for t in terms)


# ── 各路采集：返回 [{platform, title, url, heat, text}]，失败返回 [] ──

def fetch_github(item, keyword):
    out = []
    url = item.get('url') or ''
    m = re.match(r'https?://github\.com/([\w.\-]+)/([\w.\-]+)', url)
    headers = {'Accept': 'application/vnd.github+json'}
    token = os.environ.get('GITHUB_TOKEN', '')
    if token:
        headers['Authorization'] = f'Bearer {token}'
    try:
        if m:
            owner, repo = m.group(1), m.group(2).removesuffix('.git')
            info = _get_json(f'https://api.github.com/repos/{owner}/{repo}', headers)
            out.append({
                'platform': 'GitHub',
                'title': f"{owner}/{repo} ★{info.get('stargazers_count', 0)}",
                'url': info.get('html_url', url),
                'heat': f"star {info.get('stargazers_count', 0)} · open issue {info.get('open_issues_count', 0)}",
                'text': (info.get('description') or '')[:200],
            })
            issues = _get_json(
                f'https://api.github.com/repos/{owner}/{repo}/issues?state=open&sort=comments&per_page=5',
                headers)
            for iss in issues:
                if 'pull_request' in iss:
                    continue
                out.append({
                    'platform': 'GitHub Issue',
                    'title': iss.get('title', '')[:120],
                    'url': iss.get('html_url', ''),
                    'heat': f"评论 {iss.get('comments', 0)}",
                    'text': (iss.get('body') or '')[:300],
                })
        elif keyword and keyword.isascii() and item.get('content_type') in (
                'model_release', 'product_launch', 'tool_or_prompt',
                'research_paper', 'tutorial_explainer'):
            # 只搜仓库名：全文搜会捞到简介里提了一嘴的无关大仓（2026-12-15 实测）
            q = urllib.parse.quote(f'{keyword} in:name')
            data = _get_json(
                f'https://api.github.com/search/repositories?q={q}&sort=stars&per_page=3',
                headers)
            for repo in data.get('items', [])[:3]:
                if not _match(repo.get('full_name', ''), keyword):
                    continue
                out.append({
                    'platform': 'GitHub',
                    'title': f"{repo.get('full_name')} ★{repo.get('stargazers_count', 0)}",
                    'url': repo.get('html_url', ''),
                    'heat': f"star {repo.get('stargazers_count', 0)}",
                    'text': (repo.get('description') or '')[:200],
                })
    except Exception as e:
        print(f"  deep_read github 跳过: {str(e)[:80]}", flush=True)
    return out


def fetch_v2ex(item, keyword):
    out = []
    if not keyword:
        return out
    for endpoint in ('https://www.v2ex.com/api/topics/hot.json',
                     'https://www.v2ex.com/api/topics/show.json?node_name=programmer'):
        try:
            topics = _get_json(endpoint)
        except Exception as e:
            print(f"  deep_read v2ex 跳过: {str(e)[:80]}", flush=True)
            continue
        for t in topics if isinstance(topics, list) else []:
            if _match(t.get('title', ''), keyword):
                out.append({
                    'platform': 'V2EX',
                    'title': t.get('title', '')[:120],
                    'url': t.get('url', ''),
                    'heat': f"回复 {t.get('replies', 0)}",
                    'text': (t.get('content') or '')[:300],
                })
    return out[:3]


def fetch_bilibili(item, keyword):
    out = []
    if not keyword:
        return out
    headers = {'Referer': 'https://www.bilibili.com'}
    for endpoint in ('https://api.bilibili.com/x/web-interface/popular?ps=50&pn=1',
                     'https://api.bilibili.com/x/web-interface/ranking/v2?rid=36&type=all'):
        try:
            data = _get_json(endpoint, headers)
        except Exception as e:
            print(f"  deep_read bilibili 跳过: {str(e)[:80]}", flush=True)
            continue
        lst = ((data.get('data') or {}).get('list')) or []
        for v in lst:
            if _match(v.get('title', ''), keyword):
                stat = v.get('stat') or {}
                out.append({
                    'platform': 'B站',
                    'title': v.get('title', '')[:120],
                    'url': f"https://www.bilibili.com/video/{v.get('bvid', '')}",
                    'heat': f"播放 {stat.get('view', 0)}",
                    'text': (v.get('desc') or '')[:200],
                })
    # 去重
    seen, uniq = set(), []
    for o in out:
        if o['url'] not in seen:
            seen.add(o['url'])
            uniq.append(o)
    return uniq[:3]


# ── Monid 免费接口（第二期，2026-12-16 实测 $0）──
# Reddit/YouTube 搜索走 provider sft 免费档：50 次/小时、200 次/天。
# Key 由老大填仓库 Secrets（MONID_API_KEY），workflow env 传进来；
# 没 Key 就整路跳过。每次调用约 5–20 秒，超时给 60 秒。

def _monid_run(endpoint, body, api_key):
    payload = json.dumps({
        'provider': 'sft', 'endpoint': endpoint,
        'input': {'body': body},
    }).encode('utf-8')
    req = urllib.request.Request(
        'https://api.monid.ai/v1/run', data=payload,
        headers={'Content-Type': 'application/json',
                 'Authorization': f'Bearer {api_key}', **UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        resp = json.loads(r.read().decode('utf-8', 'replace'))
    return resp.get('output') or {}


def fetch_monid(item, keyword):
    out = []
    api_key = os.environ.get('MONID_API_KEY', '')
    if not api_key or not keyword or not keyword.isascii():
        return out
    # 查询带上最长的区分词收窄范围，如 "OpenAI lawsuit"，少捞同公司热闹
    terms = _extra_terms(item, keyword)
    query = keyword + (' ' + max(terms, key=len) if terms else '')
    try:
        data = _monid_run('/free/reddit/search',
                          {'query': query, 'limit': 3,
                           'postedWithin': 'this-week'}, api_key)
        for p in (data.get('posts') or [])[:3]:
            out.append({
                'platform': 'Reddit',
                'title': (p.get('title') or '')[:120],
                'url': p.get('url', ''),
                'heat': f"r/{p.get('subreddit', '')} · 赞 {p.get('likes') or 0} · 评论 {p.get('comments') or 0}",
                'text': (p.get('text') or '')[:300],
            })
    except Exception as e:
        print(f"  deep_read monid reddit 跳过: {str(e)[:80]}", flush=True)
    try:
        data = _monid_run('/free/youtube/search',
                          {'query': query, 'limit': 3}, api_key)
        for v in (data.get('videos') or [])[:3]:
            out.append({
                'platform': 'YouTube',
                'title': (v.get('title') or '')[:120],
                'url': v.get('url', ''),
                'heat': f"播放 {v.get('views') or 0} · 评论 {v.get('comments') or 0}",
                'text': (v.get('text') or '')[:300],
            })
    except Exception as e:
        print(f"  deep_read monid youtube 跳过: {str(e)[:80]}", flush=True)
    return out


# ── LLM 归纳：只根据 sources 写三行，没料留空 ──

PROMPT = """你是情报编辑。下面是一条新闻和网上找到的一手讨论材料。
只归纳与这条新闻事件直接相关的材料；同公司、同产品但讲的是别的事，忽略不写。
材料全都无关时，三行全部留空字符串。
只对上公司名、会议名、产品名不算相关：新闻标题里的具体人物、地点或事件，
材料里至少对上一处，才可以写进归纳；对不上的材料一律当无关。
只根据材料写三行归纳，材料里没有的就留空字符串，绝不编造、绝不补充常识。
每行不超过 60 字，说人话，不用「不是……是……」翻案腔，不用「一句话总结：」这类提示语。
- praise：材料里真实出现的好评或认可点
- dispute：材料里真实出现的争议、质疑或翻车点
- hands_on：材料里真实出现的实测结果、数字或上手反馈
只输出 JSON：{{"praise":"","dispute":"","hands_on":""}}

新闻标题：{title}
材料：
{materials}"""


def summarize(item, sources, last_call):
    api_key = os.environ.get('AGNES_API_KEY', '')
    if not api_key or not sources:
        return {}, last_call
    base_url = os.environ.get('AGNES_BASE_URL', 'https://api.agnes-ai.cn/v1')
    model = os.environ.get('AGNES_MODEL') or 'agnes-3.0-flash'
    materials = '\n'.join(
        f"- [{s['platform']}] {s['title']}（{s['heat']}）{s['text']}" for s in sources)
    # Agnes 免费档 10 RPM，调用间隔至少 6 秒（与 summarize_top10 同口径）
    wait = 6 - (time.time() - last_call)
    if wait > 0:
        time.sleep(wait)
    payload = json.dumps({
        'model': model,
        'messages': [{'role': 'user', 'content': PROMPT.format(
            title=item.get('ai_title') or item.get('title', ''), materials=materials)}],
        'temperature': 0.2,
    }).encode('utf-8')
    req = urllib.request.Request(
        f'{base_url}/chat/completions', data=payload,
        headers={'Content-Type': 'application/json',
                 'Authorization': f'Bearer {api_key}'})
    with urllib.request.urlopen(req, timeout=60) as r:
        resp = json.loads(r.read().decode('utf-8', 'replace'))
    last_call = time.time()
    content = resp['choices'][0]['message']['content']
    m = re.search(r'\{.*\}', content, re.S)
    if not m:
        return {}, last_call
    parsed = json.loads(m.group(0))
    lines = {}
    for k in ('praise', 'dispute', 'hands_on'):
        v = str(parsed.get(k) or '').strip()
        if v and len(v) <= 90:
            lines[k] = v
    return lines, last_call


def evidence_level(item):
    url = item.get('url') or ''
    if 'github.com' in url:
        return '一手'
    if (item.get('source_count') or 1) >= 2:
        return '多源'
    return '单源'


def pick_featured(v4, limit=10):
    pool = []
    for items in (v4.get('by_category') or {}).values():
        if isinstance(items, list):
            pool.extend(i for i in items if i.get('ai_summary'))
    pool.sort(key=lambda x: (-(x.get('ai_score') or 0), -(x.get('score') or 0)))
    featured, seen_topics = [], set()
    for it in pool:
        tp = (it.get('topic') or '').strip()
        if tp and tp in seen_topics:
            continue
        if tp:
            seen_topics.add(tp)
        featured.append(it)
        if len(featured) >= limit:
            break
    return featured


def run(date_str):
    """入口：失败只打标记不抛异常。返回写了几条 deep_read。"""
    try:
        hour = datetime.now(CST).hour
        if os.environ.get('DEEP_READ_FORCE') != '1' and not (5 <= hour <= 8 or 19 <= hour <= 22):
            print(f"DEEP_READ_SKIP 非早晚轮次（北京时间 {hour} 点），复用已有数据", flush=True)
            return 0
        v4_path = Path(f'src/data/v4/daily-{date_str}.json')
        if not v4_path.exists():
            print(f"DEEP_READ_SKIP v4 文件不存在: {v4_path}", flush=True)
            return 0
        v4 = json.load(open(v4_path, encoding='utf-8'))
        featured = pick_featured(v4)
        if not featured:
            print("DEEP_READ_SKIP 无精选条目", flush=True)
            return 0

        cache = {}
        if CACHE_PATH.exists():
            try:
                cache = json.load(open(CACHE_PATH, encoding='utf-8'))
            except Exception:
                cache = {}
        now = time.time()
        cache = {k: v for k, v in cache.items()
                 if now - v.get('ts', 0) < 7 * 24 * 3600}

        written = 0
        last_call = 0.0
        for item in featured:
            url = item.get('url') or ''
            # v3：2026-12-18 归纳相关性口径收紧（只对上公司/会议名不算），旧缓存作废
            key = hashlib.sha1(('v3' + url).encode('utf-8')).hexdigest()
            cached = cache.get(key)
            if cached and now - cached.get('ts', 0) < CACHE_TTL:
                item['deep_read'] = cached['deep_read']
                written += 1
                continue
            keyword = _keyword(item)
            sources = []
            sources += fetch_github(item, keyword)
            sources += fetch_v2ex(item, keyword)
            sources += fetch_bilibili(item, keyword)
            sources += fetch_monid(item, keyword)
            # 相关性过滤：只留讲同一件事的来历（见 _relevant）
            sources = [s for s in sources if _relevant(item, keyword, s)]
            # 同一链接去重，最多留 6 条来历
            seen, uniq = set(), []
            for s in sources:
                if s['url'] and s['url'] not in seen:
                    seen.add(s['url'])
                    uniq.append(s)
            sources = uniq[:6]
            lines = {}
            if sources:
                try:
                    lines, last_call = summarize(item, sources, last_call)
                except Exception as e:
                    print(f"  deep_read 归纳跳过: {str(e)[:80]}", flush=True)
            deep_read = {
                'sources': [{k: s[k] for k in ('platform', 'title', 'url', 'heat')}
                            for s in sources],
                'praise': lines.get('praise', ''),
                'dispute': lines.get('dispute', ''),
                'hands_on': lines.get('hands_on', ''),
                'evidence_level': evidence_level(item),
                'keyword': keyword,
                'fetched_at': datetime.now(CST).strftime('%Y-%m-%d %H:%M'),
            }
            item['deep_read'] = deep_read
            cache[key] = {'ts': now, 'deep_read': deep_read}
            written += 1
            print(f"  deep_read [{keyword}] 来历 {len(sources)} 条，"
                  f"归纳 {len(lines)} 行", flush=True)

        json.dump(v4, open(v4_path, 'w', encoding='utf-8'),
                  ensure_ascii=False, indent=1)
        # 日报页读的是 rewrite/zh 文件，按 url 把 deep_read 同步过去
        rewrite_path = Path(f'src/data/rewrite/zh/{date_str}.json')
        if rewrite_path.exists():
            try:
                rewrite = json.load(open(rewrite_path, encoding='utf-8'))
                dr_map = {i.get('url'): i['deep_read'] for i in featured
                          if i.get('url') and i.get('deep_read')}
                for ri in rewrite.get('items', []):
                    if ri.get('url') in dr_map:
                        ri['deep_read'] = dr_map[ri['url']]
                json.dump(rewrite, open(rewrite_path, 'w', encoding='utf-8'),
                          ensure_ascii=False, indent=1)
            except Exception as e:
                print(f"  deep_read 同步 rewrite 跳过: {str(e)[:80]}", flush=True)
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        json.dump(cache, open(CACHE_PATH, 'w', encoding='utf-8'),
                  ensure_ascii=False, indent=1)
        print(f"DEEP_READ_OK {written} 条", flush=True)
        return written
    except Exception as e:
        print(f"DEEP_READ_SKIP 异常: {str(e)[:120]}", flush=True)
        return 0


if __name__ == '__main__':
    date_arg = sys.argv[1] if len(sys.argv) > 1 else datetime.now(CST).strftime('%Y-%m-%d')
    run(date_arg)
