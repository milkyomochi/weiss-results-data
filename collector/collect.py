#!/usr/bin/env python3
"""Conservative WS result collector. Standard library only; no account/API key."""
from __future__ import annotations
import argparse, hashlib, json, re, time, unicodedata, signal
import urllib.request, urllib.error, urllib.parse, urllib.robotparser
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo
from discover import post_url
from integrity import (APPROVED, STRENGTH, check_ids, combine_evidence, consolidate,
                       ensure_existing_ids, norm, origin, same_entry)

ROOT = Path(__file__).resolve().parent.parent
JST = ZoneInfo("Asia/Tokyo")
AGENT = "WSResultsWatch/1.0"
VOID = {"area","base","br","col","embed","hr","img","input","link","meta","param","source","track","wbr"}
ALIASES = {"サマポケ":"Summer Pockets", "ウマ娘":"ウマ娘 プリティーダービー", "推しの子":"【推しの子】"}

class Node:
    def __init__(self, tag="", attrs=None, parent=None):
        self.tag, self.attrs, self.parent, self.children = tag, dict(attrs or []), parent, []
    def text(self):
        if self.tag in {"script","style"}: return ""
        return clean(" ".join(c.text() if isinstance(c,Node) else c for c in self.children))
    def find(self, tag=None, cls=None):
        out=[]
        for c in self.children:
            if isinstance(c,Node):
                if (tag is None or c.tag==tag) and (cls is None or cls in c.attrs.get("class","").split()):
                    out.append(c)
                out.extend(c.find(tag,cls))
        return out

class Tree(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.root=Node();self.cur=self.root;self.feed(source)
    def handle_starttag(self,tag,attrs):
        n=Node(tag,attrs,self.cur);self.cur.children.append(n)
        if tag not in VOID:self.cur=n
    def handle_startendtag(self,tag,attrs):
        self.cur.children.append(Node(tag,attrs,self.cur))
    def handle_endtag(self,tag):
        n=self.cur
        while n.parent:
            if n.tag==tag:self.cur=n.parent;return
            n=n.parent
    def handle_data(self,data):self.cur.children.append(data)

def clean(s):return re.sub(r"\s+"," ",unicodedata.normalize("NFKC",s or "")).strip()
def match(pattern,s):
    m=re.search(pattern,s,re.I)
    return clean(m.group(1)) if m else None
def strip_tags(s):return Tree(s).root.text()
def utcnow():return datetime.now(timezone.utc).isoformat(timespec="seconds")
def canonical(url):
    p=urllib.parse.urlsplit(url)
    if p.scheme not in {"https","http"}:raise ValueError("Unsupported source URL")
    host=(p.hostname or "").lower()
    if host in {"www.twitter.com","twitter.com","www.x.com","x.com"}:
        m=re.search(r"/([^/]+)/status/(\d+)",p.path)
        if m:return "https://x.com/"+m[1]+"/status/"+m[2]
    if host.endswith("c-labo.jp"):
        m=re.search(r"/blog/(\d+)/?",p.path)
        if m:return "https://www.c-labo.jp/blog/"+m[1]+"/"
    return urllib.parse.urlunsplit(("https",host,p.path.rstrip("/")+"/","",""))
def title_name(t):return ALIASES.get(clean(t),clean(t)) or None

def same_post(value, url):
    """Account casing can vary in oEmbed. Never relax the host or status ID."""
    return (post_url(value or "") or "").lower() == url.lower()

def key(record):
    url=canonical(record.get("originalUrl") or record["sourceUrl"])
    # The article headline is not an event id. X post identity survives reposts.
    discriminator=record.get("title") or record.get("deck") or ""
    if record.get("entryKey"):
        discriminator="entry|"+record["entryKey"]
    if "ws-tcg.com/" in url:
        discriminator+="|"+clean(record.get("event"))+"|"+clean(record.get("player"))
    return hashlib.sha256((url+"|"+discriminator).encode()).hexdigest()[:24]
def category(text):
    # Test non-sanctioned first: 非公認 contains 公認.
    if "非公認" in text:return "independent","発表文に「非公認」の明記あり"
    if "公認" in text:return "sanctioned","発表文に「公認」の明記あり"
    return "unknown","公認・非公認の明記を確認できず"
def rank_from(text):
    found=set(re.findall(r"準優勝|(?<!準)優勝|(?<!\d)[2-8]位|ベスト(?:4|8|16)(?!\d)|全勝",clean(text)))
    if len(found)!=1:return None
    return next(iter(found))
def explicit_date(text):
    m=re.search(r"(?<!\d)(20\d{2})[年/.-](\d{1,2})[月/.-](\d{1,2})日?",text)
    if not m:return None
    try:return datetime(*map(int,m.groups()),tzinfo=JST).date().isoformat()
    except ValueError:return None

def result_date(text, published):
    # Announcements about a later meeting often follow the actual result.
    body=re.split(r"次回|次の大会|次週|次の開催",text,maxsplit=1)[0]
    date=explicit_date(body)
    return date if date and (not published or date<=published) and date<=datetime.now(JST).date().isoformat() else None

def other_game(text):
    return re.search(r"ヴァイス(?:シュヴァルツ)?\s*(?:ロゼ|ブラウ(?!ンダスト))|(?<![a-z])WS[RB](?![a-z])|ホロカ|ホロライブカードゲーム",clean(text),re.I)

def announcement(text):
    return re.search(r"(?:優勝|全勝)(?:者)?(?:には|賞品|景品|商品|特典)|(?:参加者|参加枠)(?:を)?募集",text) and not re.search(
        r"優勝(?:者)?(?:は|:)(?!賞品|景品)|(?:優勝|全勝)おめでとう|結果発表",text)

def embedded_post(quote):
    urls={}
    for a in quote.find("a"):
        url=post_url(a.attrs.get("href",""))
        if url:urls[url.lower()]=url
    return next(iter(urls.values())) if len(urls)==1 else None

def published_date(text):
    try:return parsedate_to_datetime(text).astimezone(JST).date().isoformat()
    except (ValueError,TypeError,AttributeError):return explicit_date(text or "")
def blank(**kwargs):
    r=dict(event="",eventDate=None,publishedAt=None,category="unknown",categoryReason="公認・非公認の明記を確認できず",format=None,placement="",player=None,title=None,deck=None,organizer=None,area=None,sourceUrl="",sourceName="",originalUrl=None,deckUrl=None,evidence="repost",notes="",collectedAt=utcnow())
    r.update(images=[],relatedSources=[])
    r.update(kwargs);r["id"]=key(r);return r

def safe_url(url):
    p=urllib.parse.urlsplit(url)
    return p.scheme=="https" and bool(p.hostname) and not p.username and not p.password

def deck_images(root,source_url,post_url=None):
    """Only explicitly labelled recipe images belonging to this report, not ads/OG cards."""
    images=[];seen=set()
    post_id=post_url.rsplit("/",1)[-1] if post_url else None
    nodes=root.find("img")
    for node in nodes:
        alt=clean(node.attrs.get("alt",""))
        url=urllib.parse.urljoin(source_url,node.attrs.get("data-src") or node.attrs.get("src",""))
        if not safe_url(url) or not re.search(r"デッキ(?:レシピ|リスト)",alt):continue
        if re.search(r"お気に入り|商品|BOX|ボックス|パック|広告",alt,re.I):continue
        # The repost image filename carries the embedded post ID. Never borrow
        # a related article's recipe or an affiliate product image.
        post_match=post_id and re.search(r"(?:^|[-_/])"+re.escape(post_id)+r"(?:[-_.]|$)",urllib.parse.urlsplit(url).path)
        if re.search(r"-\d+x\d+\.[a-z]+$",url,re.I):continue
        if url in seen:continue
        thumb=url
        featured_match=False
        for candidate in nodes:
            small=urllib.parse.urljoin(source_url,candidate.attrs.get("src",""))
            if re.sub(r"-\d+x\d+(?=\.[a-z]+$)","",small,flags=re.I)==url and safe_url(small):
                if small!=url:thumb=small
                if "webfeedsFeaturedVisual" in candidate.attrs.get("class","").split():featured_match=True;break
        if post_id and not post_match:
            ordered=root.find();quotes=root.find("blockquote")
            # Older articles have Japanese filenames: accept only the main full
            # recipe image before the single report, matching its featured image.
            if not featured_match or "size-full" not in node.attrs.get("class","").split() or not quotes or ordered.index(node)>ordered.index(quotes[0]):continue
        seen.add(url)
        images.append(dict(url=url,thumbnailUrl=thumb,sourceUrl=source_url,alt=alt))
    return images[:4]

def deadline(signum, frame):
    raise TimeoutError("取得時間が上限を超えました")

class Fetcher:
    def __init__(self):self.robots={};self.requests=0;self.retries=0
    def raw(self,url):
        # One retry for a transient read, capped across all adapters. Never
        # retry a missing post or a rate limit, or exceed the 100-request cap.
        try:
            return self._read(url)
        except urllib.error.HTTPError as exc:
            if exc.code not in (408,500,502,503,504) or (exc.headers or {}).get("Retry-After"):
                raise
            if self.retries>=6:raise
        except (urllib.error.URLError,TimeoutError,ConnectionError):
            if self.retries>=6:raise
        self.retries+=1
        time.sleep(2)
        return self._read(url)
    def _read(self,url):
        if self.requests>=100:raise RuntimeError("収集上限に到達")
        self.requests+=1
        req=urllib.request.Request(url,headers={"User-Agent":AGENT,"Accept":"application/json,text/html,application/rss+xml,application/xml"})
        # Socket timeout alone does not bound a slowly streaming response.
        has_alarm=hasattr(signal,"SIGALRM")
        if has_alarm:
            prior=signal.signal(signal.SIGALRM,deadline);signal.alarm(22)
        try:
            with urllib.request.urlopen(req,timeout=12) as r:
                b=r.read(4_000_001)
                if len(b)>4_000_000:raise RuntimeError("ページ容量の上限を超過")
                return b.decode(r.headers.get_content_charset() or "utf-8",errors="replace")
        finally:
            if has_alarm:signal.alarm(0);signal.signal(signal.SIGALRM,prior)
    def get(self,url):
        parsed=urllib.parse.urlsplit(url)
        if parsed.scheme!="https" or parsed.hostname not in {"ws-tcg.com","www.c-labo.jp","ws4696.xyz"}:
            raise ValueError("収集対象外のURL")
        origin=parsed.scheme+"://"+parsed.netloc
        if origin not in self.robots:
            rp=urllib.robotparser.RobotFileParser()
            try:rp.parse(self.raw(origin+"/robots.txt").splitlines())
            except urllib.error.HTTPError as e:
                if e.code==404:rp.parse([])
                else:raise
            self.robots[origin]=rp
        if not self.robots[origin].can_fetch(AGENT,url):raise RuntimeError("robots.txtで収集が許可されていないURL")
        time.sleep(.5)
        return self.raw(url)

def parse_repost(item):
    heading=clean(item.findtext("title"))
    if not heading.startswith("【WS】") or other_game(heading):return []
    game=match(r"【WS】(.+?)(?:優勝|入賞|準優勝|全勝)デッキレシピ",heading)
    if not game:return []
    content=item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or item.findtext("description") or ""
    root=Tree(content).root
    quotes=root.find("blockquote")
    # Only the embedded report is evidence, never generic boilerplate or related posts.
    if len(quotes)!=1:return []
    quote=quotes[0]
    snippets=quote.find(cls="blogcard-snippet")
    text=snippets[0].text() if snippets else quote.text()
    rank=rank_from(text)
    if not rank or other_game(text) or announcement(text):return []
    original=embedded_post(quote)
    if not original:return []
    source=item.findtext("link") or ""
    if urllib.parse.urlsplit(source).hostname!="ws4696.xyz":return []
    source=canonical(source)
    name=match(r"デッキレシピ\((.+)\)【ヴァイス",heading)
    name=re.sub(r"(?:✨)?(?:アルバイト|スタッフ)募集中.*$","",name or "").strip()
    cat,reason=category(text)
    player=(match(r"優勝(?:者)?(?:は|:|は…)?\s*[「『【]([^」』】]{1,50})[」』】]\s*(?:様|さん)",text)
            or match(r"優勝者は[^\w「『【]*([A-Za-z0-9_]{1,30})様",text))
    deck=match(r"デッキ名\s*[:：]?\s*[【「『]([^】」』]+)[】」』]",text)
    deck=deck or match(r"[【「『]デッキ名\s*[:：]\s*([^】」』]+)[】」』]",text)
    fmt= "ネオスタンダード" if "ネオスタンダード" in text else ("タイトル限定" if "タイトルカップ" in text else None)
    event_type="非公認大会" if cat=="independent" else "公認ショップ大会" if cat=="sanctioned" else "ショップ大会" if "ショップ大会" in text else "大会結果"
    # Repost dates cannot resolve 本日 or a yearless date in an old embedded tweet.
    published=published_date(item.findtext("pubDate"))
    event_date=result_date(text,published)
    notes="紹介記事内の投稿から成績を確認。使用タイトルは記事の表記。"
    if not event_date:notes+="元投稿の「本日」等から開催日を推定していません。"
    return [blank(event=(name+" / " if name else "")+event_type,eventDate=event_date,publishedAt=published,category=cat,categoryReason=reason,format=fmt,placement=rank,player=player,title=title_name(game),deck=deck,organizer=name or None,sourceUrl=source,sourceName="しろくろ速報",sourceId="reposts",originalUrl=original,deckUrl=source,notes=notes,images=deck_images(root,source,original))]

def official_blocks(html,url,pub=None):
    root=Tree(html).root
    # Current official recipe pages use dt/dd metadata; cards/comments are not copied.
    blocks=[]
    for dl in root.find("dl"):
        current={}
        for child in dl.find("dt"):
            owner=child.parent
            while owner and owner.tag!="dl":owner=owner.parent
            if owner is not dl:continue
            siblings=child.parent.children;idx=siblings.index(child)
            dd=next((n for n in siblings[idx+1:] if isinstance(n,Node)),None)
            if not dd or dd.tag!="dd":continue
            k,v=child.text(),dd.text()
            if k=="参加大会":
                if current:blocks.append(current)
                current={}
            if k in {"参加大会","成績","ハンドルネーム","デッキ名","デッキ種別","ネオスタンダード区分","役職"}:current[k]=v
        if current:blocks.append(current)
    results=[]
    for b in blocks:
        if not b.get("参加大会") or not b.get("成績") or not b.get("ネオスタンダード区分"):continue
        rank=rank_from(b["成績"])
        if not rank:continue
        event=b["参加大会"]
        cat="official" if re.search(r"BCF\d|WGP\d|しろくろフェス|世界決勝|全国決勝",event) else "unknown"
        fmt=b.get("デッキ種別")
        if fmt and "ネオスタンダード" in fmt:fmt="ネオスタンダード"
        results.append(blank(event=event,publishedAt=pub,category=cat,categoryReason="公式サイトに掲載された公式大会の結果" if cat=="official" else "公式サイト掲載だが大会区分の明記は未確認",format=fmt,placement=rank,player=b.get("ハンドルネーム"),title=b.get("ネオスタンダード区分"),deck=b.get("デッキ名"),organizer="ブシロード" if cat=="official" else None,sourceUrl=url,sourceName="WS公式",deckUrl=url,evidence="primary",notes="公式掲載情報。1st/2ndデッキ・チーム内の役職はプレイヤー表記に保持。"))
    return results

def collect_official(fetch,source,pages,old):
    html=fetch.get(source["url"]);root=Tree(html).root
    links={}
    for a in root.find("a"):
        url=urllib.parse.urljoin(source["url"],a.attrs.get("href",""))
        if re.fullmatch(r"https://ws-tcg.com/deckrecipe/\d+/?",url):
            # The nearest list item supplies article publication date.
            ancestor=a
            for _ in range(4):
                if ancestor.tag=="li" or not ancestor.parent:break
                ancestor=ancestor.parent
            links[canonical(url)]=explicit_date(ancestor.text())
    if not links:raise RuntimeError("公式一覧の形式を確認できず")
    results=[];failures=0
    for url,pub in list(links.items())[:15]:
        try:
            found=official_blocks(fetch.get(url),url,pub)
            if not found:failures+=1
            results.extend(found)
        except Exception:failures+=1
    return results,failures,f"公式{min(len(links),15)}ページを確認し、{len(results)}件の入賞情報を取得。"+(f"{failures}ページは取得・解析できませんでした。" if failures else ""),min(len(links),15)

def parse_labo(html,url):
    root=Tree(html).root
    hs=root.find(cls="article_title");bodies=root.find(cls="article_body")
    if not hs or not bodies:return []
    title=hs[0].text()
    if "ヴァイスシュヴァルツ" not in title or any(x in title for x in ("ロゼ","ブラウ")):return []
    if not re.search(r"結果|優勝|入賞",title):return []
    # Remove links to previous results and related pages before deriving fields.
    body=bodies[0].text().split("前回の記事")[0]
    text=title+" "+body
    rank=rank_from(body)
    if not rank:return []
    cat,reason=category(text)
    dates=root.find(cls="article_date")
    pub=explicit_date(dates[0].text()) if dates else None
    event_date=explicit_date(title) or explicit_date(body)
    if not event_date and "本日" in body:event_date=pub
    deck=match(r"[【「『]([^】」』]+)[】」』]\s*デッキ(?:を|で)",body)
    player=match(r"デッキを使用された\s*[「『【]([^」』】]+)[」』】]",body) or match(r"優勝(?:者)?(?:は|:)\s*[「『【]([^」』】]+)[」』】]",body)
    page_title=(root.find("title") or [Node()])[0].text()
    shop=match(r"/\s*(.+?)の店舗ブログ",page_title)
    return [blank(event=title,eventDate=event_date,publishedAt=pub,category=cat,categoryReason=reason,placement=rank,player=player,deck=deck,organizer=shop,title=None,sourceUrl=canonical(url),sourceName="カードラボ",deckUrl=canonical(url),evidence="primary",notes="店舗ブログの発表。デッキ名から使用タイトルを推測していません。")]

def collect_labo(fetch,source,pages,old):
    root=Tree(fetch.get(source["url"])).root
    links=[]
    for a in root.find("a"):
        title=a.attrs.get("title","") or a.text()
        href=urllib.parse.urljoin(source["url"],a.attrs.get("href",""))
        if re.search(r"/blog/\d+/",href) and "ヴァイス" in title and re.search(r"結果|優勝|入賞",title) and "ロゼ" not in title and "ブラウ" not in title:
            if href not in links:links.append(href)
    results=[];failures=0
    for url in links[:12]:
        try:
            found=parse_labo(fetch.get(url),url)
            if not found:failures+=1
            results.extend(found)
        except Exception:failures+=1
    return results,failures,"WSの店舗ブログ一覧を確認。"+(f"{len(links)}件の結果記事を検出。" if links else "一覧内に新しい結果記事はありませんでした。"),min(len(links),12)

def collect_feed(fetch,source,pages,old):
    records=[];skipped=0;failed_pages=[]
    for page in range(1,pages+1):
        url=source["url"]+("?paged="+str(page) if page>1 else "")
        try:
            channel=ET.fromstring(fetch.get(url)).find("./channel")
            if channel is None:raise ET.ParseError("Missing RSS channel")
            items=channel.findall("item")
        except (OSError,ET.ParseError) as exc:
            if page==1:raise
            failed_pages.append(page)
            code=getattr(exc,"code",None)
            print(f"  RSS page {page}: {type(exc).__name__} {code or ''}",flush=True)
            # An individual malformed page must not hide all older results.
            if code in (401,403,404,410,429) or (len(failed_pages)>1 and failed_pages[-2]==page-1):break
            continue
        if not items:
            if page==1:raise ValueError("RSS先頭ページに記事がありません")
            break
        for item in items:
            queue_repost_x(item)
            parsed=parse_repost(item);records.extend(parsed)
            if not parsed:skipped+=1
    message=f"{page}ページ中{page-len(failed_pages)}ページを確認。順位の対応が不明な投稿と対象外の記事は除外（{skipped}記事）。"
    if failed_pages:message+="取得失敗ページ："+"、".join(map(str,failed_pages))+"。"
    return records,len(failed_pages),message,page

def queue_repost_x(item):
    """Keep source discovery even when a multi-placing article cannot be parsed."""
    heading=clean(item.findtext("title"))
    if not heading.startswith("【WS】") or not re.search(r"入賞|優勝|全勝",heading):return
    body=item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or item.findtext("description") or ""
    quotes=Tree(body).root.find("blockquote")
    if len(quotes)!=1:return
    url=embedded_post(quotes[0])
    if not url:return
    path=ROOT/"collector/x_sources.json";config=json.loads(path.read_text())
    if any(same_post(p["url"],url) for p in config.get("posts",[])):return
    entry=dict(url=url)
    text=heading+" "+quotes[0].text()
    if re.search(r"(?<![A-Za-z_])CS(?![A-Za-z_])",text,re.I) or any(o["name"] in text for o in config.get("csOrganizers",[])):entry["eventKind"]="cs"
    config.setdefault("posts",[]).append(entry)
    # lastDiscoveryAt belongs only to an actual public Web search.
    write_json(path,config)

def parse_x_single(payload,url,hint=None):
    hint=hint or {};url=post_url(url)
    if not url:raise ValueError("Invalid X post URL")
    if not same_post(payload.get("url"),url):raise ValueError("X response does not match post")
    root=Tree(payload.get("html","")).root
    quotes=root.find("blockquote")
    if len(quotes)!=1:return []
    paragraphs=quotes[0].find("p")
    if len(paragraphs)!=1:return []
    text=paragraphs[0].text()
    if not re.search(r"ヴァイス|(?<![A-Za-z])WS(?![A-Za-z])",text,re.I) or not re.search(r"大会|ショップ|CS|杯",text):return []
    if other_game(text) or announcement(text):return []
    rank=rank_from(text)
    if not rank or not re.search(r"結果|優勝(?:者|は|:|おめでとう)|全勝(?:は|者)|参加者|開催(?:の|された)",text):return []
    published=None
    for a in quotes[0].find("a"):
        href=a.attrs.get("href","")
        if same_post(href,url):
            try:published=datetime.strptime(a.text(),"%B %d, %Y").date().isoformat()
            except ValueError:pass
    if not published:return []
    cat,reason=category(text)
    author=clean(payload.get("author_name")) or "Xの公開投稿"
    event_type="非公認大会" if cat=="independent" else "公認大会" if cat=="sanctioned" else "大会結果"
    title=hint.get("title")
    deck=hint.get("deck") or match(r"(?:使用デッキ|デッキ名)\s*[:：]?\s*[「『【]([^」』】]+)[」』】]",text)
    for line in with_breaks(paragraphs[0]).splitlines():
        field=re.match(r"^(使用タイトル|使用デッキ(?:名)?|デッキ名|デッキ)\s*:\s*(.+?)(?=\s*(?:コメント\s*:|次回|#|pic\.twitter|https://)|$)",clean(line))
        if field:
            value=field[2].strip()
            if field[1]=="使用タイトル":title=title or value
            else:deck=deck or value
    if not title and deck in ALIASES:title=title_name(deck)
    described=re.search(r"(?:優勝|全勝)(?:者)?(?:は|:)\s*([^。、\n]{1,40}?)を(?:使用された|使用した|使った)\s*([^。、\n]{1,30}?)(?:さん|様|選手)",text)
    if described:
        deck=deck or described[1].strip(" 「」『』")
        if not title and deck in ALIASES:title=title_name(deck)
    player=((described[2].strip(" 「」『』") if described else None)
            or match(r"(?:優勝|全勝)(?:者)?(?:は|:)\s*[「『【]([^」』】]{1,50})[」』】]\s*(?:さん|様|選手)",text)
            or hint.get("player")
            or match(r"(?:優勝|全勝)(?:者)?(?:は|:)\s*((?![^\s。]*を(?:使用|使))[^\s:「」『』【】、。]{1,30}?)(?:さん|様|選手)(?=[です、。!🎉\s]|$)",text))
    related=list(hint.get("relatedSources") or [])
    if hint.get("sourceUrl") and canonical(hint["sourceUrl"])!=url:
        related.append(dict(url=hint["sourceUrl"],name=hint["sourceName"],publishedAt=hint.get("publishedAt")))
    notes="Xの公開投稿本文で成績を確認。公開日は元投稿に表示された日付。"
    if title and (hint.get("evidence")=="repost" or related):notes+="使用タイトル・画像は紹介記事も参照。"
    event_date=result_date(text,published) or hint.get("eventDate")
    if not event_date:notes+="開催日を「本日」や年のない日付から推定していません。"
    return [blank(event=author+" / "+event_type,eventDate=event_date,publishedAt=published,category=cat,categoryReason=reason,placement=rank,player=player,title=title_name(title),deck=deck,organizer=author,format=hint.get("format"),sourceUrl=url,sourceName="X",sourceId="x",originalUrl=url,deckUrl=hint.get("deckUrl") or url,evidence="primary",notes=notes,images=hint.get("images") or [],relatedSources=related,xCheckedAt=utcnow())]

def with_breaks(node):
    if isinstance(node,str):return node
    if node.tag=="br":return "\n"
    return "".join(with_breaks(c) for c in node.children)

def named_event(text):
    return match(r"(第\s*\d+\s*回\s*[^\n【】]{1,45}?(?:CS|杯|カップ))",text)

def known_cs(event):
    config=json.loads((ROOT/"collector/x_sources.json").read_text())
    return any(o["name"] in (event or "") for o in config.get("csOrganizers",[]))

def ranked_entries(lines, title_first=False):
    """Parse explicitly separated placing blocks; never assign a headline to all decks."""
    blocks=[];current=None
    for line in lines:
        if re.match(r"^(?:準決勝|予選|決勝トーナメント|ベスト32)",line):
            current=None
            continue
        # A result may put the placing after the numbered event, or announce a
        # quoted winning team in prose. Congratulatory lines are not new blocks.
        event=named_event(line)
        if event and re.fullmatch(re.escape(event)+r"\s+(準優勝|優勝|[1-8]位)[🏆🥇🥈🥉\s]*",line):
            line=line[len(event):].strip()
        announced=re.match(r"^(?:今回)?(準優勝|優勝)(?:したのは|は)\s*[「『]([^」』]+)[」』](?:チーム|の皆様)",line)
        if announced:
            current=[announced[1],[announced[2]]];blocks.append(current);continue
        m=re.match(r"^[🏆🥇🥈🥉【\s]*(準優勝|優勝|[1-8]位|ベスト(?:4|8|16))(.*)$",line)
        if m and not re.match(r"(?:賞品|景品|商品|者は|は|おめでとう|した)",m[2]):
            current=[m[1],[m[2].strip(" 🏆🥇🥈🥉・:】")]];blocks.append(current)
        elif current:current[1].append(line)
    entries=[]
    for rank,body in blocks:
        team=[]
        for raw in body:
            line=re.split(r"\s+(?:pic\.twitter|https://|#)",raw)[0]
            m=re.match(r"^(先鋒|中堅|大将)\s*[・:]?\s*(.+?)\s*[「『【(]([^」』】)]+)[」』】)]",line)
            if not m:m=re.fullmatch(r"(先鋒|中堅|大将)\s*[・:]?\s*(.+?)(?:選手|さん|様)\s+使用(?:タイトル|デッキ)?\s*:?\s*(.+)",line)
            if not m:m=re.fullmatch(r"(先鋒|中堅|大将)\s*[・:]?\s*(\S+)\s+(.+)",line)
            if m:
                player=re.sub(r"(?:選手|さん|様)$","",m[2]).strip()
                team.append(dict(placement=rank,role=m[1],player=player,title=title_name(m[3])))
        if team:
            # A malformed teammate must not receive another teammate's deck.
            if len({e["role"] for e in team})!=len(team):continue
            first=next((s for s in body if s),"")
            label=first if first and not re.match(r"先鋒|中堅|大将",first) else None
            label=next((match(r"^チーム名\s*:\s*(.+)",s) for s in body if s.startswith("チーム名")),None) or label
            for e in team:e["team"]=label
            entries.extend(team);continue
        label=next((match(r"^[「『]([^」』]+)[」』]$",s) for s in body if re.match(r"^[「『]",s)),None)
        # Some trio announcements omit roles. Preserve the explicit team and
        # player/title pairs without inventing a seat from their display order.
        pairs=[re.fullmatch(r"([^/]{1,50})/([^/]+)",s) for s in body if not re.search(r"https?://|pic\.twitter|#",s)]
        pairs=[m for m in pairs if m]
        if label and len(pairs)>1:
            entries.extend(dict(placement=rank,team=label,player=clean(m[1]),title=title_name(m[2])) for m in pairs)
            continue
        player=None;deck=None;title=None
        for line in body:
            m=re.match(r"^(.{1,50}?)(?:選手|さん|様)\s*(?:[「『【(]([^」』】)]+)[」』】)])?$",line)
            if not m:
                m=re.fullmatch(r"([^()]{1,50})\(([^()]+)\)",line)
                if m and title_first:
                    player=clean(m[2]);title=title_name(m[1]);continue
            if m:player=clean(m[1]);title=title_name(m[2]) if m[2] else title
            d=match(r"^使用(?:(?:タイトル|デッキ(?:名)?)\s*:?|:|\s+)\s*(.+?)(?=\s*(?:#|pic\.twitter|https://)|$)",line)
            if d:
                if line.startswith("使用タイトル"):title=title_name(d)
                else:deck=d
        if player and (deck or title) and not re.match(r"^(?:予選|戦績|\d+勝|\d+[-−]\d+)",title or ""):
            entries.append(dict(placement=rank,player=player,deck=deck,title=title))
    return entries

def coded_podium(text):
    """These podiums contain series codes and triggers, with no player names."""
    before_semis=re.split(r"準決勝|ベスト4",text,maxsplit=1)[0]
    pairs=re.findall(r"(準優勝|(?<!準)優勝)\s*[:・]?\s*([A-Z0-9]{2,8})\s+([^\s()]{2,25})\s*\(予選\s*\d+\s*[-−]\s*\d+\)",before_semis)
    if len(pairs)!=2 or {rank for rank,_,_ in pairs}!={"優勝","準優勝"}:return []
    return [dict(placement=rank,player=None,title=code,deck=deck) for rank,code,deck in pairs]

def legacy_problem(row):
    if row.get("sourceName")!="X":return None
    url=origin(row)
    if url.startswith("https://x.com/neokokufu/") and row.get("player") in {
            "ガルパン","フリーレン","NIKKE","東方","アサリ","ブラウンダスト","学マス","推しの子","GA","怪獣8号"}:
        return "reversed"
    if url.startswith("https://x.com/butterbeer_tcg/") and re.match(r"予選\d",row.get("title") or ""):
        return "score"
    if re.search(r"を(?:使用された|使用した|使った)",row.get("player") or ""):return "prose"
    return None

def verified_correction(old,new):
    kind=legacy_problem(old)
    if not kind or new.get("sourceName")!="X" or new.get("evidence")!="primary":return False
    if origin(old)!=origin(new) or old["placement"]!=new["placement"]:return False
    if not same_post(old["sourceUrl"],origin(old)) or not same_post(new["sourceUrl"],origin(old)):return False
    if kind=="reversed":
        return old["title"]==new.get("player") and title_name(old["player"])==new.get("title")
    if kind=="score":
        return not new.get("player") and bool(new.get("deck") and new.get("title") and new.get("entryKey"))
    parts=re.split(r"を(?:使用された|使用した|使った)",old["player"],maxsplit=1)
    return parts==[new.get("deck"),new.get("player")]

def parse_x(payload,url,hint=None):
    hint=hint or {};url=post_url(url)
    if not url:raise ValueError("Invalid X post URL")
    if not same_post(payload.get("url"),url):raise ValueError("X response does not match post")
    root=Tree(payload.get("html","")).root;quotes=root.find("blockquote")
    if len(quotes)!=1 or len(quotes[0].find("p"))!=1:return []
    paragraph=quotes[0].find("p")[0]
    lines=[clean(s) for s in with_breaks(paragraph).splitlines() if clean(s)]
    text="\n".join(lines)
    event=named_event(text) or hint.get("event")
    is_cs=bool(event and re.search(r"(?<![A-Za-z_])CS(?![A-Za-z_])",event,re.I)) or hint.get("eventKind")=="cs" or known_cs(event)
    multi=len(set(re.findall(r"準優勝|(?<!準)優勝|[1-8]位|ベスト(?:4|8|16)",text)))>1
    if not is_cs and not multi:return parse_x_single(payload,url,hint)
    # Reply posts can omit the game and event. Only a reviewed link to their
    # parent/event source supplies that context; an account name never does.
    context=hint.get("contextSourceUrl")
    reviewed_context=hint.get("game")=="ws" and event and context and safe_url(context)
    if not re.search(r"ヴァイス|(?<![A-Za-z])WS(?![A-Za-z])",text,re.I) and not reviewed_context:return []
    if other_game(text) or announcement(text):return []
    account=urllib.parse.urlsplit(url).path.split("/")[1].lower()
    if account=="butterbeer_tcg" and "予選" in text:
        entries=coded_podium(text)
    else:
        entries=ranked_entries(lines,title_first=account=="neokokufu")
    if not entries:return []
    published=None
    for a in quotes[0].find("a"):
        href=a.attrs.get("href","")
        if same_post(href,url):
            try:published=datetime.strptime(a.text(),"%B %d, %Y").date().isoformat()
            except ValueError:pass
    if not published:return []
    cat,reason=category(text);author=clean(payload.get("author_name")) or "Xの公開投稿"
    event=event or author+" / 大会結果"
    rows=[]
    for e in entries:
        candidates=[h for h in hint.get("entries",[]) if h.get("player")==e["player"] and h.get("role")==e.get("role") and h.get("placement")==e["placement"]]
        h=candidates[0] if len(candidates)==1 else hint if len(entries)==1 else {}
        related=list(h.get("relatedSources") or hint.get("relatedSources") or [])
        if context and context!=url and not any(s["url"]==context for s in related):
            related.append(dict(url=context,name="大会・返信元の確認資料",publishedAt=None))
        notes="Xの公開投稿本文で順位・選手・使用デッキの対応を確認。公開日は元投稿の表示日付。"
        if not e.get("player"):notes="元投稿の順位とデッキ表記を記録。選手名の記載はなく、括弧内の予選成績は除外。"
        if e.get("role") or e.get("team"):notes+="成績はチーム順位。各選手の掲載デッキを1件として記録。"
        if e.get("title"):notes+="使用タイトルの略称は投稿表記を保持（既存の表記統一を除く）。"
        if context:notes+="大会名・競技は関連する主催者の発表も参照。"
        event_date=hint.get("eventDate")
        if not event_date:notes+="開催日は未確認。"
        entry_key="|".join([e["placement"],e.get("role") or "",e.get("player") or "",h.get("deckSlot") or ""])
        rows.append(blank(event=event,eventKind="cs" if is_cs else None,eventDate=event_date,publishedAt=published,
            category=cat,categoryReason=reason,placement=e["placement"],player=e["player"],role=e.get("role"),team=e.get("team"),
            title=e.get("title") or h.get("title"),deck=e.get("deck") or h.get("deck"),organizer=author,format=h.get("format") or hint.get("format"),
            sourceUrl=url,sourceName="X",sourceId="x",originalUrl=url,deckUrl=h.get("deckUrl") or url,evidence="primary",
            notes=notes,images=h.get("images") or [],relatedSources=related,xCheckedAt=utcnow(),entryKey=entry_key,
            game="ws",contextSourceUrl=context))
    return rows

def prioritize_posts(posts,organizers):
    """Round-robin priority organizers before the remaining discovered posts."""
    groups={o["account"].lower():[] for o in sorted(organizers,key=lambda o:not o.get("priority"))}
    other=[]
    for url,entry in posts.items():
        account=urllib.parse.urlsplit(url).path.split("/")[1].lower()
        (groups[account] if account in groups else other).append((url,entry))
    ordered=[]
    while any(groups.values()):
        for group in groups.values():
            if group:ordered.append(group.pop(0))
    return ordered+other


def due_posts(posts, now=None):
    """Unseen posts first, newest IDs first; negative checks must not monopolize the queue."""
    now=now or datetime.now(timezone.utc)
    ready=[]
    for url,entry in posts.items():
        last=entry.get("lastCheckedAt")
        if last:
            try:
                age=(now-datetime.fromisoformat(last)).total_seconds()
                cooldown=7*86400 if entry.get("lastCheckOutcome") in {"parsed","no_result","outside_window","unavailable"} else 86400
                if age<cooldown:continue
            except (ValueError,TypeError):pass
        ready.append((url,entry))
    return sorted(ready,key=lambda pair:(bool(pair[1].get("lastCheckedAt")), -int(pair[0].rsplit("/",1)[-1]) if pair[0].rsplit("/",1)[-1].isdigit() else 0))

def unique_posts(discovery):
    def priority(p):
        return (bool(p.get("contextSourceUrl") or p.get("entries")),p.get("lastCheckedAt") or "")

    unique={};parsed=set()
    for entry in discovery.setdefault("posts",[]):
        url=post_url(entry["url"])
        if not url:continue
        key=url.lower()
        if entry.get("lastCheckOutcome")=="parsed":parsed.add(key)
        # Earlier searches sometimes queued a second casing of the same link.
        # Prefer reviewed context, then the most recent check.
        if key not in unique or priority(entry)>priority(unique[key]):
            unique[key]=entry
    # The differently-cased checkpoint may have failed on a later refresh.
    # Keep the latest attempt's cooldown and the earlier recovery obligation.
    for key in parsed:
        if unique[key].get("lastCheckOutcome")=="error":unique[key]["recoveryPending"]=True
    return unique

def needs_recovery(entry):
    return entry.get("lastCheckOutcome")=="parsed" or bool(entry.get("recoveryPending"))

def pending_recovery(discovery, rows, rejected):
    present={origin(r) for r in rows}
    return {key for key,p in unique_posts(discovery).items()
            if key not in present and key not in rejected and needs_recovery(p)}

def x_queue(discovery, hints, rejected, cs_mode):
    """Check new links first, reserving a few slots to prevent recovery starvation."""
    unique=unique_posts(discovery)
    for key,rows in hints.items():
        if key not in unique:
            entry={"url":rows[0].get("originalUrl") or rows[0]["sourceUrl"]}
            discovery["posts"].append(entry)
            unique[key]=entry
    posts={};recovery=[]
    for key,entry in unique.items():
        existing=hints.get(key,[])
        is_cs=entry.get("eventKind")=="cs" or any(r.get("eventKind")=="cs" for r in existing)
        if is_cs!=cs_mode:continue
        url=canonical(entry["url"])
        if not existing and key in rejected:continue
        # Search checkpoints survive aborted publications. Re-fetch the public
        # body; a previous "parsed" marker alone is never evidence for a row.
        if not existing and needs_recovery(entry):
            if entry.get("recoveryPending") and not due_posts({url:entry}):continue
            recovery.append((url,entry))
        else:
            posts[url]=entry
    ready=due_posts(posts)
    recovery.sort(key=lambda pair:pair[1].get("lastCheckedAt") or "",reverse=True)
    unseen=[pair for pair in ready if not pair[1].get("lastCheckedAt")]
    retries=[pair for pair in ready if pair[1].get("lastCheckedAt")]
    if cs_mode:
        unseen,recovery,retries=[prioritize_posts(dict(batch),discovery.get("csOrganizers",[]))
                                 for batch in (unseen,recovery,retries)]
    cut=(40 if cs_mode else 20)-min(4,len(recovery))
    return unseen[:cut]+recovery[:4]+unseen[cut:]+recovery[4:]+retries

def collect_x(fetch,source,pages,old):
    if getattr(fetch,"x_blocked",False) is True:
        raise RuntimeError("Xのアクセス制限を検出したため、この実行での追加取得を中止")
    discovery=json.loads((ROOT/"collector/x_sources.json").read_text())
    hints={}
    for r in old:
        url=post_url(r.get("originalUrl") or r["sourceUrl"])
        if url:hints.setdefault(url.lower(),[]).append(r)
    reviewed_path=ROOT/"data/reviewed.json"
    reviewed=json.loads(reviewed_path.read_text()) if reviewed_path.exists() else {}
    rejected={origin(r) for r in reviewed.get("rejectedResults",[])}
    results=[];failures=0;skipped=0;attempts=0;rechecked=0
    cs_mode=source["id"]=="cs"
    ordered=x_queue(discovery,hints,rejected,cs_mode)
    # Re-read entries affected by known parser bugs once, within the usual cap.
    repairs=set()
    if not cs_mode:
        entries=unique_posts(discovery)
        for key,rows in hints.items():
            if key not in entries or key in rejected or not any(map(legacy_problem,rows)):continue
            entry=entries[key]
            if entry.get("lastCheckOutcome")!="parsed" and not due_posts({key:entry}):continue
            repairs.add(key)
        ordered=[(canonical(entries[k]["url"]),entries[k]) for k in sorted(repairs)]+[
                 pair for pair in ordered if pair[0].lower() not in repairs]
    audit=[]
    for url,entry in ordered:
        if not re.fullmatch(r"https://x.com/[A-Za-z0-9_]+/status/\d+",url):continue
        existing=hints.get(url.lower(),[])
        hint={**(existing[0] if existing else {}),**{k:v for k,v in entry.items() if k!="url"}}
        if existing:hint["entries"]=merge_entry_hints(existing,entry.get("entries",[]))
        checked=[r.get("xCheckedAt") for r in existing]
        if url.lower() not in repairs and checked and all(t and (datetime.now(timezone.utc)-datetime.fromisoformat(t)).total_seconds()<7*86400 for t in checked):continue
        if attempts >= (40 if cs_mode else 20):break
        attempts+=1
        recovering=not existing and needs_recovery(entry)
        if recovering:rechecked+=1
        outcome="error";found=[];http_status=None
        try:
            # Use X's official public embed API; no login/session scraping.
            endpoint="https://publish.twitter.com/oembed?"+urllib.parse.urlencode(dict(url=url,omit_script="true",dnt="true"))
            payload=json.loads(fetch.raw(endpoint))
            found=parse_x(payload,url,hint)
            if url.lower() in repairs:
                issues=[r for r in existing if legacy_problem(r)]
                if any(sum(verified_correction(r,n) for n in found)!=1 for r in issues):
                    raise ValueError("訂正対象の投稿と順位を再確認できませんでした")
                print(f"  Verified corrections: {len(issues)}",flush=True)
            outcome="parsed" if found else "no_result"
            if found:results.extend(found)
            else:skipped+=1
            print(f"  X {attempts}: {len(found)} result(s)",flush=True)
        except urllib.error.HTTPError as e:
            failures+=1
            http_status=e.code
            if e.code in (404,410):outcome="unavailable"
            print(f"  X {attempts}: HTTP {e.code}",flush=True)
        except Exception as e:
            failures+=1
            print(f"  X {attempts}: {type(e).__name__}: {str(e)[:120]}",flush=True)
        entry.update(lastCheckedAt=utcnow(),lastCheckOutcome=outcome)
        if recovering and outcome=="error":entry["recoveryPending"]=True
        else:entry.pop("recoveryPending",None)
        audit.append(dict(url=url,outcome=outcome,records=len(found),httpStatus=http_status,recovery=recovering))
        if http_status in (401,403,429):
            fetch.x_blocked=True
            break
        time.sleep(.5)
    # Existing queue objects are updated in place. Preserve candidates added by the feed.
    write_json(ROOT/"collector/x_sources.json",discovery)
    write_json(ROOT/(".x-audit-"+source["id"]+".json"),audit)
    message=("CS主催者の" if cs_mode else "")+f"公開投稿を{attempts}件確認し、{len(results)}件の結果を取得。"
    if rechecked:message+=f"未掲載候補{rechecked}件を再確認。"
    if skipped:message+=f"対応が曖昧な投稿等は{skipped}件除外。"
    if failures:message+=f"{failures}件は取得できませんでした。"
    if getattr(fetch,"x_blocked",False) is True:message+="アクセス制限のため追加取得を中止。"
    if cs_mode:
        watched=[o for o in discovery.get("csOrganizers",[]) if o.get("priority")]
        if watched:message+="優先確認："+"・".join(o["name"] for o in watched)+"。"
        for o in watched:
            if o.get("lastDiscoveryOutcome")=="no_recent_result":message+=f"{o['name']}は{o.get('lastDiscoveryAt','日付不明')}の検索で直近結果を未確認。"
            confirmed=[r for r in [*old,*results] if r.get("eventKind")=="cs" and r.get("evidence")=="primary" and urllib.parse.urlsplit(r["sourceUrl"]).path.split("/")[1].lower()==o["account"].lower()]
            if confirmed:
                latest=max(confirmed,key=lambda r:r.get("publishedAt") or "")
                o["lastConfirmedPublishedAt"]=latest.get("publishedAt")
                o["lastConfirmedResultUrl"]=latest["sourceUrl"]
                message+=f"{o['name']}の確認済み結果の最新公開日：{latest.get('publishedAt','不明')}。"
        # Historical alternate-page errors are evidence history, not this run's failures.
        write_json(ROOT/"collector/x_sources.json",discovery)
    message+="検索・紹介記事で見つかった投稿が対象で、全投稿は網羅しません。"
    return results,failures,message,attempts

def merge_entry_hints(existing,reviewed):
    by_entrant={(r.get("placement"),r.get("role"),r.get("player")):r for r in existing}
    for r in reviewed:
        k=(r.get("placement"),r.get("role"),r.get("player"))
        by_entrant[k]={**by_entrant.get(k,{}),**r}
    return list(by_entrant.values())

def validate(record):
    required={"id","event","category","placement","sourceUrl","sourceName","evidence","collectedAt","categoryReason","notes"}
    if not required.issubset(record):raise ValueError("Missing required result fields")
    if record["category"] not in {"official","sanctioned","independent","unknown"}:raise ValueError("Invalid category")
    if record["evidence"] not in {"primary","repost","search"}:raise ValueError("Invalid evidence")
    if record.get("eventKind") not in {None,"cs"}:raise ValueError("Invalid event kind")
    if record.get("role") not in {None,"先鋒","中堅","大将"}:raise ValueError("Invalid team role")
    if any(not clean(record[k]) for k in ("id","placement","event","sourceUrl","sourceName")):
        raise ValueError("Missing identity, event, placement or source")
    for field in ("sourceUrl","originalUrl","deckUrl","contextSourceUrl"):
        if record.get(field):
            p=urllib.parse.urlsplit(record[field])
            if p.scheme!="https" or not p.hostname or p.username or p.password:raise ValueError("Unsafe URL")
    if len(record.get("images",[]))>4:raise ValueError("Too many deck images")
    for img in record.get("images",[]):
        if not all(safe_url(img.get(f,"")) for f in ("url","thumbnailUrl","sourceUrl")):raise ValueError("Unsafe image URL")
        if not img.get("alt"):raise ValueError("Missing image description")
    for source in record.get("relatedSources",[]):
        if not safe_url(source.get("url","")):raise ValueError("Unsafe related source URL")
    for field in ("eventDate","publishedAt"):
        if record.get(field):
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}",record[field]):raise ValueError("Invalid date format")
            day=datetime.strptime(record[field],"%Y-%m-%d").date()
            if day>datetime.now(JST).date():raise ValueError("Future result date")
    if any(k in record.get("event","")+str(record.get("title") or "") for k in ("ヴァイスシュヴァルツロゼ","ヴァイスシュヴァルツブラウ")):raise ValueError("Excluded game")
    return True

def write_json(path,value):
    temp=path.with_suffix(path.suffix+".tmp")
    temp.write_text(json.dumps(value,ensure_ascii=False,indent=2)+"\n")
    temp.replace(path)

def merge(previous,incoming):
    out={r["id"]:r for r in previous}
    for r in incoming:
        validate(r);existing=out.get(r["id"])
        if r.get("sourceName")=="X" and r.get("evidence")=="primary":
            fixes=[v for v in out.values() if v["sourceUrl"].lower()==r["sourceUrl"].lower() and verified_correction(v,r)]
            if len(fixes)==1:
                existing={**fixes[0],"player":r.get("player"),"entryKey":r.get("entryKey")}
                r={**r,"id":existing["id"]}
        target=APPROVED.get(r["id"])
        if target in out:
            # A replay of an old recipe can still hash to its retired ID.
            kept=consolidate([out[target],r],{r["id"]:target})[0]
            if (r.get("xCheckedAt") or "")>(kept.get("xCheckedAt") or ""):
                kept["xCheckedAt"]=r["xCheckedAt"]
            out[target]=kept
            continue
        if existing and origin(r).startswith("https://x.com/") and not same_entry(existing,r):
            # The legacy key used just a post and title. Never overwrite another
            # player's result when two players used the same deck.
            if not r.get("player") or r.get("entryKey"):
                raise ValueError("Conflicting X result identity: "+r["id"])
            r={**r,"entryKey":"|".join((r["placement"],r.get("role") or "",r["player"],""))}
            r["id"]=key(r)
            existing=out.get(r["id"])
        if not existing:
            url=canonical(r.get("originalUrl") or r["sourceUrl"])
            if url.startswith("https://ws-tcg.com/") and r.get("player"):
                candidates=[v for v in out.values() if v["sourceUrl"]==r["sourceUrl"] and same_entry(v,r)
                    and (v.get("title") in (None,"","-") or r.get("title") in (None,"","-")
                         or norm(v["title"])==norm(r["title"]))]
                if len(candidates)==1:
                    existing=candidates[0];r={**r,"id":existing["id"]}
            matches=[v for v in out.values() if url.startswith("https://x.com/") and canonical(v.get("originalUrl") or v["sourceUrl"]).lower()==url.lower()]
            entrant_matches=[v for v in matches if same_entry(v,r) and (
                (r.get("player") and v.get("player")==r["player"]) or
                (r.get("entryKey") and v.get("entryKey")==r["entryKey"] and not r.get("player") and not v.get("player")
                 and v.get("title")==r.get("title") and v.get("deck")==r.get("deck")))]
            if len(entrant_matches)==1 and (r.get("entryKey") or entrant_matches[0].get("entryKey")):
                existing=entrant_matches[0];r={**r,"id":existing["id"],"entryKey":existing.get("entryKey") or r.get("entryKey")}
            elif not r.get("entryKey") and any(v.get("entryKey") for v in matches):
                # A repost with no player is attachable only to one matching deck/rank.
                exact=[v for v in matches if v["placement"]==r["placement"] and r.get("title") and v.get("title")==r["title"] and (not r.get("player") or r["player"]==v.get("player"))]
                if len(exact)==1:existing=exact[0];r={**r,"id":existing["id"]}
                elif matches:continue
            elif not r.get("entryKey"):
                # Enrichment changes the computed key, not the identity of the
                # published row. Match again on replay even after filling title.
                compatible=[v for v in matches if not v.get("entryKey") and
                            v["placement"]==r["placement"] and
                            all(not v.get(k) or not r.get(k) or v[k]==r[k]
                                for k in ("player","role","title","deck"))]
                if len(compatible)==1:
                    existing=compatible[0]
                    r={**r,"id":existing["id"]}
        if existing:
            lower=STRENGTH[r["evidence"]]<STRENGTH[existing["evidence"]]
            merged=dict(existing) if lower else {**existing,**{k:v for k,v in r.items() if v is not None}}
            merged["id"]=r["id"]
            for field in ("title","deck","player","organizer","area","format"):
                if not merged.get(field) and r.get(field):merged[field]=r[field]
            if merged.get("title")=="-" and existing.get("title"):merged["title"]=existing["title"]
            secondary=r if lower else existing
            merged=combine_evidence(merged,secondary)
            merged["collectedAt"]=existing["collectedAt"]
            # A parser with no category evidence cannot undo a verified classification.
            if r["category"]=="unknown" and existing["category"]!="unknown":
                merged["category"]=existing["category"];merged["categoryReason"]=existing["categoryReason"]
            out[r["id"]]=merged
        else:out[r["id"]]=r
    return sorted(out.values(),key=lambda r:(r.get("publishedAt") or "",r["id"]),reverse=True)

def archive_review_statuses(state):
    """Keep one-off review limitations as history, not today's collection health."""
    historical={"cs_reviewed","ingestion_review","cs_reports"}
    records={s["id"]:s for s in state.get("reviewHistory",[])}
    for source in state.get("sources",[]):
        if source["id"] in historical:records[source["id"]]=source
    state["reviewHistory"]=list(records.values())
    state["sources"]=[s for s in state["sources"] if s["id"] not in historical]

def main():
    args=argparse.ArgumentParser()
    args.add_argument("--pages",type=int,default=3)
    args.add_argument("--merge-only",action="store_true")
    args.add_argument("--validate-only",action="store_true")
    args.add_argument("--source",action="append",choices=["official","reposts","labo","x","cs"],help="Run only selected sources; preserve other source statuses")
    opt=args.parse_args()
    if not 1<=opt.pages<=8:args.error("--pages must be 1..8")
    result_path=ROOT/"data/results.json";state_path=ROOT/"data/collection.json"
    data=json.loads(result_path.read_text());state=json.loads(state_path.read_text())
    check_ids(data)
    previous=data.copy()
    if opt.validate_only:
        for r in data["results"]:validate(r)
        print(json.dumps({"valid":True,"records":len(data["results"])}));return
    before={r["id"] for r in data["results"]};incoming=[];statuses=[]
    data["results"]=consolidate(data["results"])
    data["idAliases"]={**data.get("idAliases",{}),**{k:v for k,v in APPROVED.items() if k in before}}
    if not opt.merge_only:
        fetch=Fetcher()
        for source in json.loads((ROOT/"collector/sources.json").read_text()):
            if opt.source and source["id"] not in opt.source:continue
            print("Checking "+source["id"],flush=True)
            stamp=utcnow()
            try:
                found,errors,message,attempted={"repost_feed":collect_feed,"official":collect_official,"labo":collect_labo,"x":collect_x,"x_cs":collect_x}[source["adapter"]](fetch,source,opt.pages,merge(data["results"],incoming))
                print(f"  {len(found)} records; {errors} failed pages",flush=True)
                incoming.extend(found)
                statuses.append(dict(id=source["id"],name=source["name"],url=source["url"],status="partial" if errors else "ok",checkedAt=stamp,count=len(found),message=message,attempted=attempted,failed=errors))
                if source["adapter"] in {"x","x_cs"} and getattr(fetch,"x_blocked",False):
                    statuses[-1]["accessLimited"]=True
            except Exception as e:
                print("  "+str(e)[:100],flush=True)
                statuses.append(dict(id=source["id"],name=source["name"],url=source["url"],status="error",checkedAt=stamp,count=0,message="取得できませんでした。既存の結果は保持しています。 "+str(e)[:100]))
        state["lastRun"]=utcnow()
        state["sources"]=list({s["id"]:s for s in [*state["sources"],*statuses]}.values()) if opt.source else statuses
    reviewed_path=ROOT/"data/reviewed.json"
    rejected_ids=set()
    if reviewed_path.exists():
        reviewed=json.loads(reviewed_path.read_text())
        incoming.extend(r for r in reviewed["results"] if r["id"] not in data["idAliases"])
        rejected_ids={r["id"] for r in reviewed.get("rejectedResults",[]) if r.get("id")}
        # Supplemental searches report their own checked time; stale searches never
        # overwrite a fresh successful feed status or pretend to run again.
        for s in reviewed.get("sources",[]):
            if s["id"] not in {"cs_reviewed","ingestion_review","cs_reports"}:continue
            current=next((x for x in state["sources"] if x["id"]==s["id"]),None)
            if not current:state["sources"].append(s)
            elif (s.get("checkedAt") or "") >= (current.get("checkedAt") or ""):
                current.update(s)
    # Retired collection source; retain its previously published results.
    state["sources"]=[s for s in state["sources"] if s["id"]!="labo"]
    archive_review_statuses(state)
    data["results"]=consolidate([r for r in merge(data["results"],incoming) if r["id"] not in rejected_ids])
    for r in data["results"]:validate(r)
    ensure_existing_ids(previous,data,rejected_ids)
    data["updatedAt"]=utcnow();data["schemaVersion"]=3
    added=len({r["id"] for r in data["results"]}-before)
    state["lastAdded"]=(state.get("lastAdded",0)+added) if opt.merge_only else added
    write_json(result_path,data);write_json(state_path,state)
    print(json.dumps({"records":len(data["results"]),"added":added,"sources":state["sources"]},ensure_ascii=False))

if __name__=="__main__":main()
